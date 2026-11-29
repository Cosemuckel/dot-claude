"""Multi-process stress tests for the roadmap store's WAL writers and readers.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -p test_multiprocess_wal_stress.py -v

Unlike test_store_concurrency.py (threads, one process), these tests start real OS processes with the spawn
start method, which is the only start method on Windows. Each process opens its own sqlite3 connection through
store.connect, so the workload exercises cross-process WAL locking. Workers are top-level functions so they
pickle, and the module is safe to run as a script because every process start goes through the child's
import of this module, never through a top-level side effect.

Determinism: the per-writer plan is derived from a seeded random.Random, and every expected count is computed
from the same plan in the parent. No assertion depends on timing or on how the scheduler interleaves processes;
the only sleep-free synchronisation is process join. Each test owns a temporary directory that tearDown removes.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# One store module for the whole run, parent and children alike; see test_store_concurrency.py.
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
SEED = 20260611
WRITERS = 4
MILESTONES_PER_WRITER = 3
SHARED_WPS_PER_WRITER = 3
READERS = 2
READER_SNAPSHOTS = 25
# Each store call is one transaction. A retry is only ever issued for database_busy, which the store raises
# after BEGIN or COMMIT failed, so nothing from the failed attempt is visible. The bound stops a livelock from
# hiding as an endless loop.
MAX_BUSY_ATTEMPTS = 50
PROCESS_JOIN_TIMEOUT_S = 60
CRASH_EXIT_CODE = 3
WRITER_OPS_PER_MILESTONE = ("insert_milestone", "insert_wp", "insert_wp", "update_wp", "update_milestone", "insert_caveat")


def writer_resolve_decisions(index: int) -> list[bool]:
    """Seeded per-milestone choice of whether the writer resolves its caveat. Pure, so the parent can recompute it."""
    rng = random.Random(f"{SEED}:writer:{index}")
    return [rng.random() < 0.5 for _ in range(MILESTONES_PER_WRITER)]


def expected_op_names(decisions: list[bool]) -> list[str]:
    names: list[str] = []
    for resolve in decisions:
        names.extend(WRITER_OPS_PER_MILESTONE)
        if resolve:
            names.append("update_caveat")
    names.extend(["insert_wp"] * SHARED_WPS_PER_WRITER)
    return names


def _with_busy_retry(fn: Any, report: dict[str, Any]) -> Any:
    """Run one store call, retrying only database_busy. Any other StoreError or exception propagates."""
    attempts = 0
    while True:
        try:
            result = fn()
        except store.StoreError as exc:
            if exc.code != "database_busy" or not exc.retryable:
                raise
            if attempts == MAX_BUSY_ATTEMPTS:
                raise
            attempts += 1
            report["busy_retries"] += 1
            continue
        report["max_op_busy_retries"] = max(report["max_op_busy_retries"], attempts)
        return result


def _revision_of(name: str, result: Any) -> int:
    if name == "insert_caveat":
        return int(result.created_revision)
    if name == "update_caveat":
        if result.resolved_revision is None:
            raise AssertionError("update_caveat to resolved returned no resolved_revision")
        return int(result.resolved_revision)
    return int(result.updated_revision)


def _write_report(report_dir: str, name: str, report: dict[str, Any]) -> None:
    with open(os.path.join(report_dir, f"{name}.json"), "w", encoding="utf-8") as handle:
        json.dump(report, handle)


def _new_writer_report(index: int) -> dict[str, Any]:
    return {
        "role": "writer",
        "index": index,
        "ops": [],
        "busy_retries": 0,
        "max_op_busy_retries": 0,
        "fatal": None,
    }


def _writer_entry(db_path: str, index: int, shared_id: str, report_dir: str) -> None:
    report = _new_writer_report(index)
    try:
        conn = store.connect(db_path)
        try:
            _run_writer_plan(conn, index, shared_id, report)
        finally:
            conn.close()
    except Exception as exc:  # recorded in the report; the parent fails the test on any fatal value
        report["fatal"] = f"{type(exc).__name__}: {exc}"
    finally:
        _write_report(report_dir, f"writer-{index}", report)


def _run_writer_plan(conn: sqlite3.Connection, index: int, shared_id: str, report: dict[str, Any]) -> None:
    def run(name: str, fn: Any) -> Any:
        result = _with_busy_retry(fn, report)
        report["ops"].append([name, _revision_of(name, result)])
        return result

    for m, resolve in enumerate(writer_resolve_decisions(index)):
        milestone = run(
            "insert_milestone",
            lambda m=m: store.insert_milestone(conn, series="milestone_short", title=f"w{index}-m{m}", mtype="build"),
        )
        wp0 = run(
            "insert_wp",
            lambda: store.insert_wp(conn, milestone.id, title=f"w{index}-m{m}-wp0", kind="build", depth="full"),
        )
        wp1 = run(
            "insert_wp",
            lambda: store.insert_wp(conn, milestone.id, title=f"w{index}-m{m}-wp1", kind="build", depth="full"),
        )
        run("update_wp", lambda: store.update_wp(conn, wp0.id, status="done"))
        run("update_milestone", lambda: store.update_milestone(conn, milestone.id, status="in-progress"))
        caveat = run(
            "insert_caveat",
            lambda: store.insert_caveat(conn, kind="note", text=f"w{index}-m{m}-caveat", wp_id=wp1.id),
        )
        if resolve:
            run("update_caveat", lambda: store.update_caveat(conn, caveat.id, requested_state="resolved"))

    for s in range(SHARED_WPS_PER_WRITER):
        run(
            "insert_wp",
            lambda: store.insert_wp(conn, shared_id, title=f"w{index}-shared-{s}", kind="build", depth="full"),
        )


def _read_snapshot(conn: sqlite3.Connection, shared_id: str) -> dict[str, Any]:
    """Read the revision, milestones and shared-milestone WPs inside one WAL read transaction."""
    try:
        conn.execute("BEGIN")
    except sqlite3.Error as exc:
        raise store.map_error(exc, "read") from exc
    try:
        revision = store.get_revision(conn)
        milestones = store.list_milestones(conn)
        shared = store.get_milestone(conn, shared_id)
        shared_wps = store.list_wps(conn, shared_id)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if shared is None:
        raise AssertionError(f"shared milestone {shared_id} missing from snapshot")
    return {
        "revision": revision,
        "milestone_seqs": [m.seq for m in milestones],
        "max_row_revision": max([m.updated_revision for m in milestones] + [w.updated_revision for w in shared_wps]),
        "shared_next_wp_seq": shared.next_wp_seq,
        "shared_wp_seqs": [w.seq for w in shared_wps],
    }


def _reader_entry(db_path: str, index: int, shared_id: str, report_dir: str) -> None:
    report: dict[str, Any] = {
        "role": "reader",
        "index": index,
        "snapshots": [],
        "violations": [],
        "busy_retries": 0,
        "max_op_busy_retries": 0,
        "fatal": None,
    }
    try:
        conn = store.connect(db_path)
        try:
            previous_revision = 0
            previous_count = 0
            for _ in range(READER_SNAPSHOTS):
                snap = _with_busy_retry(lambda: _read_snapshot(conn, shared_id), report)
                count = len(snap["milestone_seqs"])
                shared_count = len(snap["shared_wp_seqs"])
                report["snapshots"].append([snap["revision"], count, shared_count])
                if snap["revision"] < previous_revision:
                    report["violations"].append(f"revision went backwards {previous_revision} -> {snap['revision']}")
                if count < previous_count:
                    report["violations"].append(f"milestone count went backwards {previous_count} -> {count}")
                if snap["max_row_revision"] > snap["revision"]:
                    report["violations"].append("row revision exceeds roadmap revision in one snapshot")
                if snap["milestone_seqs"] != list(range(1, count + 1)):
                    report["violations"].append("milestone seqs not contiguous in one snapshot")
                if snap["shared_wp_seqs"] != list(range(1, shared_count + 1)):
                    report["violations"].append("shared WP seqs not contiguous in one snapshot")
                if snap["shared_next_wp_seq"] != shared_count + 1:
                    report["violations"].append("shared next_wp_seq disagrees with WP rows in one snapshot")
                previous_revision = snap["revision"]
                previous_count = count
        finally:
            conn.close()
    except Exception as exc:  # recorded in the report; the parent fails the test on any fatal value
        report["fatal"] = f"{type(exc).__name__}: {exc}"
    finally:
        _write_report(report_dir, f"reader-{index}", report)


def _crash_writer_entry(db_path: str) -> None:
    """Hold the write lock, stage a milestone inside the transaction, and die without COMMIT or ROLLBACK."""
    conn = store.connect(db_path)
    conn.execute("BEGIN IMMEDIATE")
    store.insert_milestone_in_tx(store.Writes(conn), series="milestone_short", title="never committed", mtype="build")
    os._exit(CRASH_EXIT_CODE)


class _ProcessTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-wal-stress-test-", dir=scratch)
        self.db_path = os.path.join(self.tmp_dir, "roadmap.db")
        self.report_dir = os.path.join(self.tmp_dir, "reports")
        os.makedirs(self.report_dir)
        self.conns: list[sqlite3.Connection] = []
        self.ctx = multiprocessing.get_context("spawn")
        conn = self.open_conn()
        store.migrate(conn)

    def tearDown(self) -> None:
        for conn in self.conns:
            conn.close()
        shutil.rmtree(self.tmp_dir)

    def open_conn(self) -> sqlite3.Connection:
        conn = store.connect(self.db_path)
        self.conns.append(conn)
        return conn

    def run_processes(self, processes: list[Any]) -> None:
        for process in processes:
            process.start()
        for process in processes:
            process.join(PROCESS_JOIN_TIMEOUT_S)
        hung = [process.name for process in processes if process.is_alive()]
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
        if hung:
            self.fail(f"processes still running after {PROCESS_JOIN_TIMEOUT_S} s: {hung}")
        for process in processes:
            self.assertEqual(process.exitcode, 0, f"{process.name} exited with {process.exitcode}")

    def load_reports(self, prefix: str, count: int) -> list[dict[str, Any]]:
        reports = []
        for index in range(count):
            path = os.path.join(self.report_dir, f"{prefix}-{index}.json")
            with open(path, encoding="utf-8") as handle:
                reports.append(json.load(handle))
        return reports


class MultiprocessWalStressTests(_ProcessTestCase):
    def test_multiprocess_writers_and_readers_keep_every_write_and_invariant(self) -> None:
        seed = store.insert_milestone(
            self.open_conn(), series="milestone_short", title="Shared", mtype="build"
        )
        shared_id = seed.id
        start_revision = store.get_revision(self.open_conn())

        writers = [
            self.ctx.Process(
                target=_writer_entry,
                args=(self.db_path, index, shared_id, self.report_dir),
                name=f"writer-{index}",
            )
            for index in range(WRITERS)
        ]
        readers = [
            self.ctx.Process(
                target=_reader_entry,
                args=(self.db_path, index, shared_id, self.report_dir),
                name=f"reader-{index}",
            )
            for index in range(READERS)
        ]
        self.run_processes(writers + readers)

        writer_reports = self.load_reports("writer", WRITERS)
        reader_reports = self.load_reports("reader", READERS)
        for report in writer_reports + reader_reports:
            self.assertIsNone(report["fatal"], f"{report['role']} {report['index']} failed")
            self.assertEqual(report.get("violations", []), [], f"{report['role']} {report['index']} saw bad state")
            self.assertLess(report["max_op_busy_retries"], MAX_BUSY_ATTEMPTS)

        # Every committed write bumps the revision exactly once, so the per-writer plans fix the total.
        all_revisions: list[int] = []
        for index, report in enumerate(writer_reports):
            decisions = writer_resolve_decisions(index)
            self.assertEqual([name for name, _ in report["ops"]], expected_op_names(decisions))
            revisions = [revision for _, revision in report["ops"]]
            self.assertEqual(revisions, sorted(set(revisions)), f"writer {index} revisions not strictly monotonic")
            all_revisions.extend(revisions)
        total_ops = sum(len(expected_op_names(writer_resolve_decisions(i))) for i in range(WRITERS))
        self.assertEqual(len(all_revisions), total_ops)
        self.assertEqual(len(set(all_revisions)), total_ops, "two committed writes shared a revision")
        self.assertEqual(sorted(all_revisions), list(range(start_revision + 1, start_revision + total_ops + 1)))

        for report in reader_reports:
            revisions = [snap[0] for snap in report["snapshots"]]
            self.assertEqual(revisions, sorted(revisions), "reader saw the revision go backwards")

        conn = self.open_conn()
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(store.get_revision(conn), start_revision + total_ops)

        milestones = store.list_milestones(conn)
        self.assertEqual(len(milestones), 1 + WRITERS * MILESTONES_PER_WRITER)
        self.assertEqual({m.seq for m in milestones}, set(range(1, len(milestones) + 1)))
        self.assertEqual(
            {m.title for m in milestones if m.id != shared_id},
            {f"w{i}-m{m}" for i in range(WRITERS) for m in range(MILESTONES_PER_WRITER)},
        )
        self.assertEqual(
            sorted(m.title for m in milestones if m.status == "in-progress"),
            sorted(f"w{i}-m{m}" for i in range(WRITERS) for m in range(MILESTONES_PER_WRITER)),
        )

        shared = store.get_milestone(conn, shared_id)
        shared_wps = store.list_wps(conn, shared_id)
        shared_total = WRITERS * SHARED_WPS_PER_WRITER
        self.assertEqual(shared.next_wp_seq, shared_total + 1)
        self.assertEqual([w.seq for w in shared_wps], list(range(1, shared_total + 1)))
        self.assertEqual(
            {w.title for w in shared_wps},
            {f"w{i}-shared-{s}" for i in range(WRITERS) for s in range(SHARED_WPS_PER_WRITER)},
        )

        wp_total = WRITERS * MILESTONES_PER_WRITER * 2 + shared_total
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM wp").fetchone()[0], wp_total)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM wp WHERE status = 'done'").fetchone()[0],
            WRITERS * MILESTONES_PER_WRITER,
        )

        resolved_expected = sum(sum(writer_resolve_decisions(i)) for i in range(WRITERS))
        caveat_total = WRITERS * MILESTONES_PER_WRITER
        states = dict(conn.execute("SELECT state, COUNT(*) FROM caveat GROUP BY state").fetchall())
        self.assertEqual(states.get("resolved", 0), resolved_expected)
        self.assertEqual(states.get("open", 0), caveat_total - resolved_expected)
        self.assertEqual(sum(states.values()), caveat_total)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM caveat WHERE state = 'resolved' AND resolved_revision IS NULL").fetchone()[0],
            0,
        )


class CrashedWriterTests(_ProcessTestCase):
    def test_writer_killed_inside_transaction_leaves_no_partial_state(self) -> None:
        observer = self.open_conn()
        revision_before = store.get_revision(observer)
        milestones_before = store.list_milestones(observer)
        self.assertEqual(milestones_before, [])

        crasher = self.ctx.Process(target=_crash_writer_entry, args=(self.db_path,), name="crash-writer")
        crasher.start()
        crasher.join(PROCESS_JOIN_TIMEOUT_S)
        self.assertFalse(crasher.is_alive(), "crash writer did not exit")
        self.assertEqual(crasher.exitcode, CRASH_EXIT_CODE)

        conn = self.open_conn()
        self.assertEqual(store.get_revision(conn), revision_before)
        self.assertEqual(store.list_milestones(conn), [])
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

        # The abandoned transaction released the write lock and did not consume an ID, so the next write is M1.
        recovered = store.insert_milestone(conn, series="milestone_short", title="After crash", mtype="build")
        self.assertEqual(recovered.id, "M1")
        self.assertEqual(recovered.updated_revision, revision_before + 1)
        self.assertEqual(store.get_revision(conn), revision_before + 1)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])


if __name__ == "__main__":
    unittest.main()
