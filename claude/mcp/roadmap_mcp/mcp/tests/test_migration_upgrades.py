"""Migration upgrade tests: every historical user_version reaches the current schema with its data intact.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The supported version is len(store._STEPS), so the versions exercised here are derived from the migration chain
rather than hard-coded. The shipped chain has only the baseline step, so a multi-step upgrade is exercised with a
synthetic additive step (_probe_step) that is patched in per test and never shipped.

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
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# One store module for the whole test run; a second copy would carry a second StoreError class.
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
BASELINE_TABLES = (
    "roadmap_state",
    "id_counter",
    "milestone",
    "wp",
    "milestone_dependency",
    "wp_dependency",
    "caveat",
)
StepFn = Callable[[sqlite3.Connection], None]


def _probe_step(conn: sqlite3.Connection) -> None:
    # A synthetic additive step (new table, as docs/roadmap-mcp-schema.md prefers). Test-only; never shipped.
    conn.execute("CREATE TABLE migration_probe (id INTEGER PRIMARY KEY, note TEXT NOT NULL)")
    conn.execute("INSERT INTO migration_probe (note) VALUES ('written by the probe step')")


def _extended_chain() -> tuple[StepFn, ...]:
    # Call outside any mock.patch of store._STEPS so the shipped steps are the prefix.
    return tuple(store._STEPS) + (_probe_step,)


def _counting(steps: Sequence[StepFn], applied: list[int]) -> tuple[StepFn, ...]:
    def counted(index: int, step: StepFn) -> StepFn:
        def run(conn: sqlite3.Connection) -> None:
            applied.append(index)
            step(conn)

        return run

    return tuple(counted(index, step) for index, step in enumerate(steps, start=1))


def _user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {name for (name,) in rows if not name.startswith("sqlite_")}


def _schema_snapshot(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name").fetchall()


def _table_rows(conn: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    # Every baseline table in rowid order, so a comparison catches changed, added, or dropped rows.
    return {
        name: conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in BASELINE_TABLES
    }


def _file_digest(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _seed(conn: sqlite3.Connection) -> None:
    # Data that every upgrade must carry forward: counters, both dependency kinds, open and resolved caveats.
    alpha = store.insert_milestone(conn, series="milestone_short", title="Alpha", mtype="build")
    beta = store.insert_milestone(
        conn, series="milestone_short", title="Beta", mtype="audit", description="audit scope"
    )
    build_wp = store.insert_wp(conn, alpha.id, title="Build piece", kind="build", depth="surface", scope="src/a.py")
    review_wp = store.insert_wp(conn, alpha.id, title="Review piece", kind="review", depth="full", calls=3)
    store.add_wp_dependency(conn, review_wp.id, build_wp.id)
    store.add_milestone_dependency(conn, beta.id, alpha.id)
    store.insert_caveat(conn, kind="risk", text="watch the seam", wp_id=build_wp.id)
    resolved = store.insert_caveat(conn, kind="blocker", text="cleared", milestone_id=beta.id)
    store.update_caveat(conn, resolved.id, requested_state="resolved")


class UpgradeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-upgrade-test-", dir=scratch)
        self.conns: list[sqlite3.Connection] = []

    def tearDown(self) -> None:
        for conn in self.conns:
            conn.close()
        shutil.rmtree(self.tmp_dir)

    def path(self, name: str) -> str:
        return os.path.join(self.tmp_dir, name)

    def open_conn(self, name: str) -> sqlite3.Connection:
        conn = store.connect(self.path(name))
        self.conns.append(conn)
        return conn

    def upgrade_from(self, chain: tuple[StepFn, ...], version: int) -> sqlite3.Connection:
        """Build a database at `version` with the first `version` steps, seed it, then migrate to the full chain."""
        conn = self.open_conn(f"upgrade-from-{version}-of-{len(chain)}.db")
        with mock.patch.object(store, "_STEPS", chain[:version]):
            store.migrate(conn)
        self.assertEqual(_user_version(conn), version)

        before: dict[str, list[tuple[Any, ...]]] | None = None
        if version >= 1:
            # Version 0 has no tables yet, so there is no data to carry forward.
            _seed(conn)
            before = _table_rows(conn)
            self.assertTrue(before["milestone"])
            self.assertTrue(before["caveat"])

        with mock.patch.object(store, "_STEPS", chain):
            store.migrate(conn)
        self.assertEqual(_user_version(conn), len(chain))
        self.assertTrue(set(BASELINE_TABLES) <= _user_tables(conn))
        if before is not None:
            after = _table_rows(conn)
            for name in BASELINE_TABLES:
                self.assertEqual(after[name], before[name], f"table {name} changed during upgrade")
        return conn


class UpgradeFromEveryVersionTests(UpgradeTestCase):
    def test_every_historical_version_upgrades_to_current_with_data_intact(self) -> None:
        chain = tuple(store._STEPS)
        for version in range(len(chain) + 1):
            with self.subTest(version=version):
                conn = self.upgrade_from(chain, version)
                self.assertEqual(_user_version(conn), len(store._STEPS))

    def test_multi_step_upgrade_applies_every_later_step_from_every_version(self) -> None:
        chain = _extended_chain()
        for version in range(len(chain) + 1):
            with self.subTest(version=version):
                conn = self.upgrade_from(chain, version)
                self.assertEqual(_user_version(conn), len(chain))
                # The probe step runs exactly once for every starting version, including the no-op case.
                probe_rows = conn.execute("SELECT COUNT(*) FROM migration_probe").fetchone()[0]
                self.assertEqual(probe_rows, 1)


class IdempotentReopenTests(UpgradeTestCase):
    def test_reopening_a_current_database_applies_no_steps_and_changes_nothing(self) -> None:
        chain = _extended_chain()
        conn = self.open_conn("current.db")
        with mock.patch.object(store, "_STEPS", chain):
            store.migrate(conn)
        _seed(conn)
        rows = _table_rows(conn)
        schema = _schema_snapshot(conn)
        conn.close()

        applied: list[int] = []
        with mock.patch.object(store, "_STEPS", _counting(chain, applied)):
            reopened = self.open_conn("current.db")
            store.migrate(reopened)
            store.migrate(reopened)

        self.assertEqual(applied, [])
        self.assertEqual(_user_version(reopened), len(chain))
        self.assertEqual(_table_rows(reopened), rows)
        self.assertEqual(_schema_snapshot(reopened), schema)
        self.assertFalse(reopened.in_transaction)


class NewerVersionRefusalTests(UpgradeTestCase):
    def test_database_from_a_newer_build_is_refused_and_left_unchanged(self) -> None:
        chain = _extended_chain()
        conn = self.open_conn("newer.db")
        with mock.patch.object(store, "_STEPS", chain):
            store.migrate(conn)
        _seed(conn)
        rows = _table_rows(conn)
        conn.close()
        digest_before = _file_digest(self.path("newer.db"))

        reopened = self.open_conn("newer.db")
        # The shipped chain is one step shorter than the version this file was written with.
        with self.assertRaises(store.StoreError) as ctx:
            store.migrate(reopened)
        error = ctx.exception
        self.assertEqual(error.code, "migration_refused")
        self.assertFalse(error.retryable)
        self.assertEqual(
            error.details,
            {"database_version": len(chain), "supported_version": len(store._STEPS)},
        )
        self.assertFalse(reopened.in_transaction)
        self.assertEqual(_user_version(reopened), len(chain))
        self.assertEqual(_table_rows(reopened), rows)

        reopened.close()
        self.assertEqual(_file_digest(self.path("newer.db")), digest_before)

    def test_any_user_version_above_supported_is_refused_and_data_is_kept(self) -> None:
        supported = len(store._STEPS)
        for version in (supported + 1, supported + 7, 2**31 - 1):
            with self.subTest(version=version):
                name = f"refuse-{version}.db"
                conn = self.open_conn(name)
                store.migrate(conn)
                _seed(conn)
                rows = _table_rows(conn)
                conn.execute(f"PRAGMA user_version = {version}")
                conn.close()
                digest_before = _file_digest(self.path(name))

                reopened = self.open_conn(name)
                with self.assertRaises(store.StoreError) as ctx:
                    store.migrate(reopened)
                self.assertEqual(ctx.exception.code, "migration_refused")
                self.assertEqual(
                    ctx.exception.details,
                    {"database_version": version, "supported_version": supported},
                )
                self.assertEqual(_user_version(reopened), version)
                self.assertEqual(_table_rows(reopened), rows)

                reopened.close()
                self.assertEqual(_file_digest(self.path(name)), digest_before)


if __name__ == "__main__":
    unittest.main()
