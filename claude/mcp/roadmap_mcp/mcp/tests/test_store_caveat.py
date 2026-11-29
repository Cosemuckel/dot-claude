"""Store-level tests for update_caveat (M4 WP7): revision bumps, COALESCE semantics, unknown_id, illegal_transition.

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Each test owns a temporary database in its own directory. Directories are created under the path in the
ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import os
import shutil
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


class CaveatStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-caveat-store-test-", dir=scratch)
        self.conn = store.connect(os.path.join(self.tmp_dir, "roadmap.db"))
        store.migrate(self.conn)
        self.milestone = store.insert_milestone(self.conn, series="milestone_short", title="M", mtype="build")
        self.wp = store.insert_wp(self.conn, self.milestone.id, title="W", kind="build", depth="surface")

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmp_dir)

    def open_caveat(self, kind: str = "blocker", text: str = "original", *, on_wp: bool = True) -> store.Caveat:
        if on_wp:
            return store.insert_caveat(self.conn, kind=kind, text=text, wp_id=self.wp.id)
        return store.insert_caveat(self.conn, kind=kind, text=text, milestone_id=self.milestone.id)


class UpdateCaveatRevisionTests(CaveatStoreTestCase):
    def test_insert_caveat_bumps_revision_once_and_stamps_created_revision(self) -> None:
        before = store.get_revision(self.conn)
        caveat = self.open_caveat()
        self.assertEqual(store.get_revision(self.conn), before + 1)
        self.assertEqual(caveat.created_revision, before + 1)
        self.assertEqual(caveat.state, "open")
        self.assertIsNone(caveat.resolved_revision)

    def test_resolve_bumps_revision_once_and_sets_resolved_revision_to_it(self) -> None:
        caveat = self.open_caveat()
        before = store.get_revision(self.conn)
        resolved = store.update_caveat(self.conn, caveat.id, requested_state="resolved")
        self.assertEqual(store.get_revision(self.conn), before + 1)
        self.assertEqual(resolved.state, "resolved")
        self.assertEqual(resolved.resolved_revision, before + 1)
        self.assertEqual(resolved.resolved_revision, store.get_revision(self.conn))
        self.assertEqual(resolved.created_revision, caveat.created_revision)

    def test_open_write_bumps_revision_and_leaves_resolved_revision_null(self) -> None:
        caveat = self.open_caveat(kind="risk")
        before = store.get_revision(self.conn)
        updated = store.update_caveat(self.conn, caveat.id, requested_state="open", kind="note")
        self.assertEqual(store.get_revision(self.conn), before + 1)
        self.assertEqual(updated.state, "open")
        self.assertIsNone(updated.resolved_revision)

    def test_resolve_and_kind_change_in_one_write_is_allowed(self) -> None:
        caveat = self.open_caveat(kind="blocker")
        resolved = store.update_caveat(self.conn, caveat.id, requested_state="resolved", kind="note")
        self.assertEqual(resolved.state, "resolved")
        self.assertEqual(resolved.kind, "note")
        self.assertIsNotNone(resolved.resolved_revision)


class UpdateCaveatCoalesceTests(CaveatStoreTestCase):
    def test_none_kind_keeps_kind_and_none_text_keeps_text(self) -> None:
        caveat = self.open_caveat(kind="risk", text="keep")
        text_only = store.update_caveat(self.conn, caveat.id, requested_state="open", text="changed")
        self.assertEqual((text_only.kind, text_only.text), ("risk", "changed"))
        kind_only = store.update_caveat(self.conn, caveat.id, requested_state="open", kind="note")
        self.assertEqual((kind_only.kind, kind_only.text), ("note", "changed"))

    def test_owner_and_created_revision_are_never_changed_by_update(self) -> None:
        caveat = self.open_caveat(kind="risk", text="a")
        updated = store.update_caveat(self.conn, caveat.id, requested_state="open", kind="note", text="b")
        self.assertEqual(updated.milestone_id, caveat.milestone_id)
        self.assertEqual(updated.wp_id, caveat.wp_id)
        self.assertEqual(updated.created_revision, caveat.created_revision)

    def test_update_is_visible_through_get_caveat(self) -> None:
        caveat = self.open_caveat()
        store.update_caveat(self.conn, caveat.id, requested_state="open", text="fresh")
        self.assertEqual(store.get_caveat(self.conn, caveat.id).text, "fresh")


class UpdateCaveatErrorTests(CaveatStoreTestCase):
    def test_unknown_id_raises_unknown_id_and_writes_nothing(self) -> None:
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            store.update_caveat(self.conn, 999, requested_state="resolved")
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.details, {"entity": "caveat", "id": 999, "role": "caveat"})
        self.assertEqual(store.get_revision(self.conn), before)
        self.assertIsNone(store.get_caveat(self.conn, 999))

    def test_resolved_caveat_refuses_reopen_resolve_and_kind_change(self) -> None:
        caveat = self.open_caveat(kind="blocker")
        resolved = store.update_caveat(self.conn, caveat.id, requested_state="resolved")
        before = store.get_revision(self.conn)

        for requested_state, kwargs, expected_to in (
            ("open", {}, "open"),
            ("resolved", {}, "resolved"),
            ("open", {"kind": "note"}, "open"),
            ("open", {"text": "edited"}, "open"),
        ):
            with self.subTest(requested_state=requested_state, kwargs=kwargs):
                with self.assertRaises(store.StoreError) as ctx:
                    store.update_caveat(self.conn, caveat.id, requested_state=requested_state, **kwargs)
                self.assertEqual(ctx.exception.code, "illegal_transition")
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(
                    ctx.exception.details,
                    {"entity": "caveat", "id": caveat.id, "from": "resolved", "to": expected_to},
                )

        self.assertEqual(store.get_revision(self.conn), before)
        self.assertEqual(store.get_caveat(self.conn, caveat.id), resolved)

    def test_failed_update_leaves_the_row_unchanged(self) -> None:
        caveat = self.open_caveat(kind="risk", text="before")
        before = store.get_revision(self.conn)
        with self.assertRaises(store.StoreError):
            store.update_caveat(self.conn, 999, requested_state="open", kind="note", text="after")
        self.assertEqual(store.get_caveat(self.conn, caveat.id), caveat)
        self.assertEqual(store.get_revision(self.conn), before)

    def test_get_caveat_returns_none_for_unknown_id(self) -> None:
        self.assertIsNone(store.get_caveat(self.conn, 999))


if __name__ == "__main__":
    unittest.main()
