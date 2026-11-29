"""Surface tests for concurrent WAL writers and CRUD atomicity in the roadmap store.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Each test owns a temporary directory that tearDown removes. Directories are created under the path in the
ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
Every connection is a separate sqlite3 connection, so each one sees only committed state, as separate
processes would.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# One store module for the whole test run; a second copy would carry a second StoreError class.
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
SQLITE_BUSY_PRIMARY = 5
WRITERS = 2
WRITES_PER_WRITER = 10
# connect() fixes busy_timeout at BUSY_TIMEOUT_MS and takes no timeout argument. The wait test lowers it on its
# own connection with a PRAGMA, as test_store_core.py does, so the blocked writer fails in milliseconds.
SHORT_BUSY_TIMEOUT_MS = 50


class StoreConcurrencyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-concurrency-test-", dir=scratch)
        self.db_path = os.path.join(self.tmp_dir, "roadmap.db")
        self.conns: list[sqlite3.Connection] = []
        store.migrate(self.open_conn())

    def tearDown(self) -> None:
        for conn in self.conns:
            conn.close()
        shutil.rmtree(self.tmp_dir)

    def open_conn(self) -> sqlite3.Connection:
        conn = store.connect(self.db_path)
        self.conns.append(conn)
        return conn


class ConcurrentWriterTests(StoreConcurrencyTestCase):
    def test_two_connections_writing_distinct_milestones_both_persist_without_lost_update(self) -> None:
        start_revision = store.get_revision(self.open_conn())
        barrier = threading.Barrier(WRITERS)
        errors: list[BaseException] = []

        def writer(index: int) -> None:
            conn = None
            try:
                conn = store.connect(self.db_path)
                barrier.wait()
                for n in range(WRITES_PER_WRITER):
                    store.insert_milestone(conn, series="milestone_short", title=f"writer-{index}-{n}", mtype="build")
            except BaseException as exc:  # collected and re-raised by the main thread, never swallowed
                errors.append(exc)
            finally:
                if conn is not None:
                    conn.close()

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

        total = WRITERS * WRITES_PER_WRITER
        reader = self.open_conn()
        milestones = store.list_milestones(reader)
        self.assertEqual(len(milestones), total)
        self.assertEqual({m.seq for m in milestones}, set(range(1, total + 1)))
        self.assertEqual(
            {m.title for m in milestones},
            {f"writer-{i}-{n}" for i in range(WRITERS) for n in range(WRITES_PER_WRITER)},
        )
        # Each committed write bumps the revision exactly once, so every write stamps a distinct revision.
        self.assertEqual(
            sorted(m.updated_revision for m in milestones),
            list(range(start_revision + 1, start_revision + total + 1)),
        )
        self.assertEqual(store.get_revision(reader), start_revision + total)


class CrudAtomicityTests(StoreConcurrencyTestCase):
    def test_failed_wp_insert_leaves_no_revision_bump_or_counter_change_visible_to_another_connection(self) -> None:
        writer = self.open_conn()
        observer = self.open_conn()
        milestone = store.insert_milestone(writer, series="milestone_short", title="Base", mtype="build")
        revision_before = store.get_revision(observer)

        # insert_wp bumps the revision and advances next_wp_seq before the INSERT fails on the status CHECK.
        with self.assertRaises(store.StoreError) as ctx:
            store.insert_wp(writer, milestone.id, title="Bad status", kind="build", depth="full", status="bogus")
        error = ctx.exception
        self.assertEqual(error.code, "storage_error")
        self.assertFalse(error.retryable)
        self.assertIsInstance(error.__cause__, sqlite3.Error)
        self.assertFalse(writer.in_transaction)

        self.assertEqual(store.get_revision(observer), revision_before)
        self.assertEqual(store.get_milestone(observer, milestone.id), milestone)
        self.assertEqual(store.list_wps(observer, milestone.id), [])

        # The rolled-back seq is not consumed: the next successful WP is still WP1 at revision + 1.
        wp = store.insert_wp(observer, milestone.id, title="Good", kind="build", depth="full")
        self.assertEqual(wp.id, f"{milestone.id}.WP1")
        self.assertEqual(wp.updated_revision, revision_before + 1)
        self.assertEqual(store.get_revision(observer), revision_before + 1)


class WriteLockTests(StoreConcurrencyTestCase):
    def test_reader_sees_pre_write_state_while_writer_holds_begin_immediate(self) -> None:
        seed = self.open_conn()
        milestone = store.insert_milestone(seed, series="milestone_short", title="Original", mtype="build")
        reader = self.open_conn()
        holder = self.open_conn()
        revision_before = store.get_revision(reader)

        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE roadmap_state SET revision = revision + 1 WHERE id = 1")
        holder.execute("UPDATE milestone SET title = 'Changed' WHERE id = ?", (milestone.id,))
        # WAL: the reader is not blocked by the write lock and sees the last committed snapshot.
        observed_revision = store.get_revision(reader)
        observed_milestone = store.get_milestone(reader, milestone.id)
        holder.execute("COMMIT")

        self.assertEqual(observed_revision, revision_before)
        self.assertEqual(observed_milestone, milestone)
        self.assertEqual(store.get_revision(reader), revision_before + 1)
        self.assertEqual(store.get_milestone(reader, milestone.id).title, "Changed")

    def test_writer_blocked_past_busy_timeout_gets_database_busy_then_succeeds_after_release(self) -> None:
        holder = self.open_conn()
        waiter = self.open_conn()
        observer = self.open_conn()
        waiter.execute(f"PRAGMA busy_timeout = {SHORT_BUSY_TIMEOUT_MS}")
        revision_before = store.get_revision(observer)

        holder.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(store.StoreError) as ctx:
                store.insert_milestone(waiter, series="milestone_short", title="Blocked", mtype="build")
        finally:
            holder.execute("ROLLBACK")

        error = ctx.exception
        self.assertEqual(error.code, "database_busy")
        self.assertTrue(error.retryable)
        self.assertEqual(error.details["operation"], "write")
        self.assertIsInstance(error.__cause__, sqlite3.Error)
        self.assertEqual(error.__cause__.sqlite_errorcode & 0xFF, SQLITE_BUSY_PRIMARY)
        self.assertFalse(waiter.in_transaction)
        self.assertEqual(store.get_revision(observer), revision_before)
        self.assertEqual(store.list_milestones(observer), [])

        # Retry after release: the same write now commits once and bumps the revision once.
        retried = store.insert_milestone(waiter, series="milestone_short", title="Blocked", mtype="build")
        self.assertEqual(store.get_revision(observer), revision_before + 1)
        self.assertEqual(retried.updated_revision, revision_before + 1)
        self.assertEqual(store.get_milestone(observer, retried.id), retried)


if __name__ == "__main__":
    unittest.main()
