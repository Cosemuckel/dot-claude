"""CRUD primitive tests for the roadmap store (WP3): milestones, WPs, dependencies, caveats, and revisions.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Each test owns a temporary database in its own directory. Directories are created under the path in the
ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# One store module for the whole test run; a second copy would carry a second StoreError class.
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"


class CrudTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-crud-test-", dir=scratch)
        self.conn = store.connect(os.path.join(self.tmp_dir, "roadmap.db"))
        store.migrate(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmp_dir)

    def milestone(self, title: str = "Milestone", series: store.IdSeries = "milestone_short") -> store.Milestone:
        return store.insert_milestone(self.conn, series=series, title=title, mtype="build")

    def wp(self, milestone_id: str, title: str = "Work") -> store.Wp:
        return store.insert_wp(self.conn, milestone_id, title=title, kind="build", depth="surface")


class MilestoneCrudTests(CrudTestCase):
    def test_get_revision_starts_at_zero_after_migrate(self) -> None:
        self.assertEqual(store.get_revision(self.conn), 0)

    def test_insert_milestone_allocates_short_id_and_starts_wp_counter_at_one(self) -> None:
        first = self.milestone("First")
        self.assertEqual(first.id, "M1")
        self.assertEqual(first.seq, 1)
        self.assertEqual(first.next_wp_seq, 1)
        self.assertEqual(first.title, "First")
        self.assertEqual(first.status, "planned")
        self.assertEqual(self.milestone("Second").id, "M2")

    def test_insert_milestone_bumps_revision_once_and_stamps_the_row(self) -> None:
        before = store.get_revision(self.conn)
        created = self.milestone()
        self.assertEqual(store.get_revision(self.conn), before + 1)
        self.assertEqual(created.updated_revision, before + 1)

    def test_long_series_starts_at_m1000(self) -> None:
        self.assertEqual(self.milestone("Long", series="milestone_long").id, "M1000")

    def test_get_milestone_returns_row_or_none(self) -> None:
        created = self.milestone("Only")
        self.assertEqual(store.get_milestone(self.conn, "M1"), created)
        self.assertIsNone(store.get_milestone(self.conn, "M9"))

    def test_list_milestones_orders_by_seq_not_insertion(self) -> None:
        self.milestone("Long", series="milestone_long")  # M1000, inserted first
        self.milestone("Short")  # M1
        self.assertEqual([m.id for m in store.list_milestones(self.conn)], ["M1", "M1000"])

    def test_update_milestone_sets_supplied_fields_and_bumps_revision(self) -> None:
        self.milestone("Old")
        before = store.get_revision(self.conn)
        updated = store.update_milestone(self.conn, "M1", status="in-progress")
        self.assertEqual(updated.status, "in-progress")
        self.assertEqual(updated.title, "Old")
        self.assertEqual(updated.updated_revision, before + 1)
        self.assertEqual(store.get_revision(self.conn), before + 1)

    def test_update_milestone_missing_id_raises_unknown_id_and_writes_nothing(self) -> None:
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            store.update_milestone(self.conn, "M9", title="x")
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.details, {"entity": "milestone", "id": "M9", "role": "target"})
        self.assertEqual(store.get_revision(self.conn), before)


class WpCrudTests(CrudTestCase):
    def test_insert_wp_gives_milestone_dot_wp_seq_and_advances_counter(self) -> None:
        self.milestone()
        before = store.get_revision(self.conn)
        first = self.wp("M1")
        self.assertEqual(first.id, "M1.WP1")
        self.assertEqual(first.seq, 1)
        self.assertEqual(first.status, "todo")
        self.assertEqual(first.updated_revision, before + 1)
        self.assertEqual(store.get_revision(self.conn), before + 1)
        milestone = store.get_milestone(self.conn, "M1")
        assert milestone is not None
        self.assertEqual(milestone.next_wp_seq, 2)
        self.assertEqual(self.wp("M1").id, "M1.WP2")

    def test_insert_wp_into_missing_milestone_raises_unknown_id_and_writes_nothing(self) -> None:
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            self.wp("M9")
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details["entity"], "milestone")
        self.assertEqual(store.get_revision(self.conn), before)

    def test_get_wp_returns_row_or_none(self) -> None:
        self.milestone()
        created = self.wp("M1")
        self.assertEqual(store.get_wp(self.conn, "M1.WP1"), created)
        self.assertIsNone(store.get_wp(self.conn, "M1.WP9"))

    def test_list_wps_orders_by_seq_and_stays_within_one_milestone(self) -> None:
        self.milestone("A")  # M1
        self.milestone("B")  # M2
        self.wp("M2", "Other")
        for _ in range(11):  # WP10 and WP11 must sort after WP2 by seq, unlike a text sort
            self.wp("M1")
        self.assertEqual(
            [w.id for w in store.list_wps(self.conn, "M1")],
            [f"M1.WP{seq}" for seq in range(1, 12)],
        )
        self.assertEqual([w.id for w in store.list_wps(self.conn, "M2")], ["M2.WP1"])

    def test_update_wp_status_changes_status_and_bumps_revision(self) -> None:
        self.milestone()
        self.wp("M1")
        before = store.get_revision(self.conn)
        updated = store.update_wp(self.conn, "M1.WP1", status="done")
        self.assertEqual(updated.status, "done")
        self.assertEqual(updated.title, "Work")
        self.assertEqual(updated.updated_revision, before + 1)
        self.assertEqual(store.get_revision(self.conn), before + 1)
        self.assertEqual(store.get_wp(self.conn, "M1.WP1"), updated)

    def test_update_wp_missing_id_raises_unknown_id_and_writes_nothing(self) -> None:
        self.milestone()
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            store.update_wp(self.conn, "M1.WP7", status="done")
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details, {"entity": "wp", "id": "M1.WP7", "role": "target"})
        self.assertEqual(store.get_revision(self.conn), before)

    def test_invalid_status_raises_storage_error_and_rolls_back(self) -> None:
        self.milestone()
        created = self.wp("M1")
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            store.update_wp(self.conn, "M1.WP1", status="archived")
        error = ctx.exception
        self.assertEqual(error.code, "storage_error")
        self.assertFalse(error.retryable)
        self.assertEqual(error.details, {"sqlite_code": "SQLITE_CONSTRAINT_CHECK"})
        self.assertIsInstance(error.__cause__, sqlite3.IntegrityError)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(store.get_wp(self.conn, "M1.WP1"), created)
        self.assertEqual(store.get_revision(self.conn), before)


class WpDependencyTests(CrudTestCase):
    def test_add_list_remove_wp_dependency(self) -> None:
        self.milestone()
        self.wp("M1")
        self.wp("M1")
        store.add_wp_dependency(self.conn, "M1.WP2", "M1.WP1")
        self.assertEqual(store.list_wp_dependencies(self.conn, "M1.WP2"), ["M1.WP1"])
        self.assertEqual(store.list_wp_dependencies(self.conn, "M1.WP1"), [])
        self.assertTrue(store.remove_wp_dependency(self.conn, "M1.WP2", "M1.WP1"))
        self.assertEqual(store.list_wp_dependencies(self.conn, "M1.WP2"), [])
        self.assertFalse(store.remove_wp_dependency(self.conn, "M1.WP2", "M1.WP1"))

    def test_remove_absent_wp_dependency_returns_false_and_writes_nothing(self) -> None:
        self.milestone()
        self.wp("M1")
        self.wp("M1")
        before = store.get_revision(self.conn)
        self.assertFalse(store.remove_wp_dependency(self.conn, "M1.WP2", "M1.WP1"))
        self.assertEqual(store.get_revision(self.conn), before)

    def test_list_wp_dependencies_orders_by_milestone_seq_then_wp_seq(self) -> None:
        self.milestone("A")  # M1, seq 1
        self.milestone("B")  # M2, seq 2
        self.milestone("C", series="milestone_long")  # M1000, seq 1000; text order would put it before M2
        self.wp("M1")  # M1.WP1
        target = self.wp("M1")  # M1.WP2
        dep_in_m2 = self.wp("M2")
        dep_in_m1000 = self.wp("M1000")
        for dep_id in (dep_in_m1000.id, dep_in_m2.id, "M1.WP1"):
            store.add_wp_dependency(self.conn, target.id, dep_id)
        self.assertEqual(
            store.list_wp_dependencies(self.conn, target.id),
            ["M1.WP1", "M2.WP1", "M1000.WP1"],
        )

    def test_duplicate_or_missing_endpoint_wp_dependency_raises_storage_error(self) -> None:
        self.milestone()
        self.wp("M1")
        self.wp("M1")
        store.add_wp_dependency(self.conn, "M1.WP2", "M1.WP1")
        before = store.get_revision(self.conn)
        for dep_id in ("M1.WP1", "M1.WP9"):  # duplicate edge, then a WP that does not exist
            with self.subTest(depends_on=dep_id):
                with self.assertRaises(store.StoreError) as ctx:
                    store.add_wp_dependency(self.conn, "M1.WP2", dep_id)
                self.assertEqual(ctx.exception.code, "storage_error")
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(store.get_revision(self.conn), before)
        self.assertEqual(store.list_wp_dependencies(self.conn, "M1.WP2"), ["M1.WP1"])


class MilestoneDependencyTests(CrudTestCase):
    def test_add_list_remove_milestone_dependency_orders_by_target_seq(self) -> None:
        self.milestone("A")  # M1, seq 1
        self.milestone("B")  # M2, seq 2
        self.milestone("C", series="milestone_long")  # M1000, seq 1000
        self.milestone("D")  # M3
        store.add_milestone_dependency(self.conn, "M3", "M1000")
        store.add_milestone_dependency(self.conn, "M3", "M2")
        store.add_milestone_dependency(self.conn, "M3", "M1")
        self.assertEqual(store.list_milestone_dependencies(self.conn, "M3"), ["M1", "M2", "M1000"])
        self.assertEqual(store.list_milestone_dependencies(self.conn, "M1"), [])
        self.assertTrue(store.remove_milestone_dependency(self.conn, "M3", "M1"))
        self.assertEqual(store.list_milestone_dependencies(self.conn, "M3"), ["M2", "M1000"])
        self.assertFalse(store.remove_milestone_dependency(self.conn, "M3", "M1"))

    def test_duplicate_milestone_dependency_raises_storage_error_and_writes_nothing(self) -> None:
        self.milestone("A")
        self.milestone("B")
        store.add_milestone_dependency(self.conn, "M2", "M1")
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            store.add_milestone_dependency(self.conn, "M2", "M1")
        self.assertEqual(ctx.exception.code, "storage_error")
        self.assertEqual(store.get_revision(self.conn), before)
        self.assertEqual(store.list_milestone_dependencies(self.conn, "M2"), ["M1"])


class CaveatCrudTests(CrudTestCase):
    def test_insert_caveat_with_milestone_owner_is_open(self) -> None:
        self.milestone()
        before = store.get_revision(self.conn)
        caveat = store.insert_caveat(self.conn, kind="risk", text="Depends on vendor API", milestone_id="M1")
        self.assertIsInstance(caveat.id, int)
        self.assertEqual(caveat.milestone_id, "M1")
        self.assertIsNone(caveat.wp_id)
        self.assertEqual(caveat.kind, "risk")
        self.assertEqual(caveat.state, "open")
        self.assertIsNone(caveat.resolved_revision)
        self.assertEqual(caveat.created_revision, before + 1)
        self.assertEqual(store.get_caveat(self.conn, caveat.id), caveat)
        self.assertIsNone(store.get_caveat(self.conn, caveat.id + 999))

    def test_insert_caveat_with_wp_owner_is_open(self) -> None:
        self.milestone()
        self.wp("M1")
        caveat = store.insert_caveat(self.conn, kind="blocker", text="Waiting on review", wp_id="M1.WP1")
        self.assertIsNone(caveat.milestone_id)
        self.assertEqual(caveat.wp_id, "M1.WP1")
        self.assertEqual(caveat.kind, "blocker")
        self.assertEqual(caveat.state, "open")
        self.assertIsNone(caveat.resolved_revision)

    def test_list_caveats_returns_only_the_selected_owner_in_id_order(self) -> None:
        self.milestone("A")  # M1
        self.milestone("B")  # M2
        self.wp("M1")
        first_on_m1 = store.insert_caveat(self.conn, kind="note", text="first", milestone_id="M1")
        on_wp = store.insert_caveat(self.conn, kind="note", text="on wp", wp_id="M1.WP1")
        second_on_m1 = store.insert_caveat(self.conn, kind="risk", text="second", milestone_id="M1")
        on_m2 = store.insert_caveat(self.conn, kind="note", text="other milestone", milestone_id="M2")
        self.assertEqual(
            [c.id for c in store.list_caveats(self.conn, milestone_id="M1")],
            [first_on_m1.id, second_on_m1.id],
        )
        self.assertEqual([c.id for c in store.list_caveats(self.conn, wp_id="M1.WP1")], [on_wp.id])
        self.assertEqual([c.id for c in store.list_caveats(self.conn, milestone_id="M2")], [on_m2.id])

    def test_list_caveats_requires_exactly_one_owner_selector(self) -> None:
        self.milestone()
        self.wp("M1")
        with self.assertRaises(ValueError):
            store.list_caveats(self.conn)
        with self.assertRaises(ValueError):
            store.list_caveats(self.conn, milestone_id="M1", wp_id="M1.WP1")

    def test_insert_caveat_needs_exactly_one_owner_and_writes_nothing(self) -> None:
        self.milestone()
        self.wp("M1")
        before = store.get_revision(self.conn)
        for owners in ({}, {"milestone_id": "M1", "wp_id": "M1.WP1"}):
            with self.subTest(owners=owners):
                with self.assertRaises(store.StoreError) as ctx:
                    store.insert_caveat(self.conn, kind="note", text="orphan", **owners)
                self.assertEqual(ctx.exception.code, "storage_error")
                self.assertEqual(store.get_revision(self.conn), before)
        self.assertEqual(store.list_caveats(self.conn, milestone_id="M1"), [])


if __name__ == "__main__":
    unittest.main()
