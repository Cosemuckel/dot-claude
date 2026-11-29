"""Surface tests for the roadmap store core: connect pragmas, transactions, error mapping, migrations.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Each test owns a temporary directory that tearDown removes. Directories are created under the path in the
ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# One store module for the whole test run; a second copy would carry a second StoreError class.
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
EXPECTED_TABLES = frozenset(
    {
        "roadmap_state",
        "id_counter",
        "milestone",
        "wp",
        "milestone_dependency",
        "wp_dependency",
        "caveat",
    }
)
SQLITE_BUSY_PRIMARY = 5


def _user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {name for (name,) in rows if not name.startswith("sqlite_")}


def _user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _schema_snapshot(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name").fetchall()


def _file_digest(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class FakeSqliteError(sqlite3.Error):
    """A sqlite3.Error carrying a chosen extended result code, for classification tests."""

    def __init__(self, code: int | None) -> None:
        super().__init__("synthetic")
        self.sqlite_errorcode = code  # type: ignore[assignment]


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-store-test-", dir=scratch)
        self.db_path = os.path.join(self.tmp_dir, "roadmap.db")
        self.conns: list[sqlite3.Connection] = []

    def tearDown(self) -> None:
        for conn in self.conns:
            conn.close()
        shutil.rmtree(self.tmp_dir)

    def open_conn(self) -> sqlite3.Connection:
        conn = store.connect(self.db_path)
        self.conns.append(conn)
        return conn


class ConnectTests(StoreTestCase):
    def test_connect_sets_wal_foreign_keys_and_busy_timeout(self) -> None:
        conn = self.open_conn()
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(store.BUSY_TIMEOUT_MS, 5000)

    def test_connect_is_autocommit(self) -> None:
        conn = self.open_conn()
        self.assertFalse(conn.in_transaction)

    def test_unopenable_path_maps_to_storage_error(self) -> None:
        missing_parent = os.path.join(self.tmp_dir, "missing", "roadmap.db")
        with self.assertRaises(store.StoreError) as ctx:
            store.connect(missing_parent)
        self.assertEqual(ctx.exception.code, "storage_error")
        self.assertFalse(ctx.exception.retryable)
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.OperationalError)


class TransactionTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.conn = self.open_conn()
        self.conn.execute("CREATE TABLE t (x INTEGER NOT NULL)")

    def row_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM t").fetchone()[0])

    def test_commits_on_success(self) -> None:
        with store.transaction(self.conn) as tx:
            tx.execute("INSERT INTO t (x) VALUES (1)")
        self.assertFalse(self.conn.in_transaction)
        other = self.open_conn()
        self.assertEqual(other.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)

    def test_rolls_back_on_exception_and_propagates_it(self) -> None:
        with self.assertRaises(ValueError):
            with store.transaction(self.conn) as tx:
                tx.execute("INSERT INTO t (x) VALUES (1)")
                raise ValueError("boom")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.row_count(), 0)

    def test_sqlite_error_inside_block_rolls_back_and_maps_to_storage_error(self) -> None:
        with self.assertRaises(store.StoreError) as ctx:
            with store.transaction(self.conn, "write") as tx:
                tx.execute("INSERT INTO t (x) VALUES (1)")
                tx.execute("INSERT INTO no_such_table (x) VALUES (1)")
        error = ctx.exception
        self.assertEqual(error.code, "storage_error")
        self.assertFalse(error.retryable)
        self.assertEqual(error.details, {"sqlite_code": "SQLITE_ERROR"})
        self.assertNotIn("no_such_table", error.message)
        self.assertIsInstance(error.__cause__, sqlite3.OperationalError)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.row_count(), 0)


class ErrorMappingTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.conn = self.open_conn()
        self.conn.execute("CREATE TABLE t (x INTEGER NOT NULL)")

    def test_busy_and_locked_codes_including_extended_map_to_database_busy(self) -> None:
        for code in (5, 6, 261, 262, 773):  # BUSY, LOCKED, BUSY_RECOVERY, LOCKED_SHAREDCACHE, BUSY_TIMEOUT
            with self.subTest(code=code):
                mapped = store.map_error(FakeSqliteError(code), "read")
                self.assertEqual(mapped.code, "database_busy")
                self.assertTrue(mapped.retryable)
                self.assertEqual(mapped.details, {"operation": "read", "timeout_ms": 5000})

    def test_other_codes_map_to_storage_error(self) -> None:
        for code in (1, 14, 19, None):  # ERROR, CANTOPEN, CONSTRAINT, no code attached
            with self.subTest(code=code):
                mapped = store.map_error(FakeSqliteError(code), "write")
                self.assertEqual(mapped.code, "storage_error")
                self.assertFalse(mapped.retryable)

    def test_real_constraint_violation_maps_to_storage_error(self) -> None:
        with self.assertRaises(sqlite3.Error) as ctx:
            self.conn.execute("INSERT INTO t (x) VALUES (NULL)")
        mapped = store.map_error(ctx.exception, "write")
        self.assertEqual(mapped.code, "storage_error")
        self.assertFalse(mapped.retryable)
        self.assertEqual(mapped.details, {"sqlite_code": "SQLITE_CONSTRAINT_NOTNULL"})

    def test_held_begin_immediate_lock_maps_to_database_busy(self) -> None:
        holder = self.open_conn()
        waiter = self.open_conn()
        # The mapping is under test, not the wait; a zero timeout fails at once instead of after 5 s.
        waiter.execute("PRAGMA busy_timeout = 0")
        holder.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(store.StoreError) as ctx:
                with store.transaction(waiter, "write"):
                    pass
        finally:
            holder.execute("ROLLBACK")
        error = ctx.exception
        self.assertEqual(error.code, "database_busy")
        self.assertTrue(error.retryable)
        self.assertEqual(error.details, {"operation": "write", "timeout_ms": 5000})
        self.assertIsInstance(error.__cause__, sqlite3.Error)
        self.assertEqual(error.__cause__.sqlite_errorcode & 0xFF, SQLITE_BUSY_PRIMARY)
        self.assertFalse(waiter.in_transaction)


class MigrationTests(StoreTestCase):
    def test_fresh_database_migrates_to_version_1_with_seven_tables(self) -> None:
        conn = self.open_conn()
        store.migrate(conn)
        self.assertEqual(_user_version(conn), 1)
        self.assertEqual(_user_tables(conn), EXPECTED_TABLES)

    def test_second_migrate_is_a_noop(self) -> None:
        conn = self.open_conn()
        store.migrate(conn)
        before = _schema_snapshot(conn)

        applied: list[int] = []
        real_step = store._step_1_baseline

        def counting_step(step_conn: sqlite3.Connection) -> None:
            applied.append(1)
            real_step(step_conn)

        with mock.patch.object(store, "_STEPS", (counting_step,)):
            store.migrate(conn)

        self.assertEqual(applied, [])
        self.assertEqual(_user_version(conn), 1)
        self.assertEqual(_schema_snapshot(conn), before)

    def test_newer_user_version_is_refused_and_file_is_unchanged(self) -> None:
        conn = self.open_conn()
        conn.execute("PRAGMA user_version = 2")
        conn.close()
        self.conns.clear()
        digest_before = _file_digest(self.db_path)

        conn = self.open_conn()
        with self.assertRaises(store.StoreError) as ctx:
            store.migrate(conn)
        error = ctx.exception
        self.assertEqual(error.code, "migration_refused")
        self.assertFalse(error.retryable)
        self.assertEqual(error.details, {"database_version": 2, "supported_version": 1})
        self.assertEqual(_user_version(conn), 2)
        self.assertEqual(_user_tables(conn), set())

        conn.close()
        self.assertEqual(_file_digest(self.db_path), digest_before)

    def test_broken_first_step_leaves_user_version_unchanged(self) -> None:
        def broken_step(step_conn: sqlite3.Connection) -> None:
            step_conn.execute("CREATE TABLE partial_step (id INTEGER)")
            step_conn.execute("CREATE TABLE broken (")  # incomplete statement: sqlite3 raises

        conn = self.open_conn()
        with mock.patch.object(store, "_STEPS", (broken_step,)):
            with self.assertRaises(store.StoreError) as ctx:
                store.migrate(conn)
        self.assertEqual(ctx.exception.code, "storage_error")
        self.assertFalse(ctx.exception.retryable)
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.Error)
        self.assertEqual(_user_version(conn), 0)
        self.assertEqual(_user_tables(conn), set())
        self.assertFalse(conn.in_transaction)

    def test_broken_later_step_keeps_last_applied_version(self) -> None:
        def broken_step(step_conn: sqlite3.Connection) -> None:
            step_conn.execute("CREATE TABLE partial_step (id INTEGER)")
            step_conn.execute("CREATE TABLE broken (")

        conn = self.open_conn()
        with mock.patch.object(store, "_STEPS", (store._step_1_baseline, broken_step)):
            with self.assertRaises(store.StoreError) as ctx:
                store.migrate(conn)
        self.assertEqual(ctx.exception.code, "storage_error")
        self.assertEqual(_user_version(conn), 1)
        self.assertEqual(_user_tables(conn), EXPECTED_TABLES)
        self.assertNotIn("partial_step", _user_tables(conn))


if __name__ == "__main__":
    unittest.main()
