"""Handler tests for roadmap_caveat and roadmap_query (M4 WP7).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Reuses the request helpers and per-test temporary database of HandlerTestCase (test_server_handlers.py), so requests
go through server.handle_message as tools/call messages and store.STORE_PATH points at a temporary file. Expected
error codes and details follow docs/roadmap-mcp-errors-caveats.md and the engine's caveat transition rules.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from test_server_handlers import LEVEL_REASON, HandlerTestCase  # noqa: E402

LEVELS = ("L0", "L1", "L2", "L3")
TEXT_MAX = 500


def _wp_ids(projection: dict[str, Any]) -> list[str]:
    """WP IDs in a query or poll projection, whatever the level's layout (flat at L0/L1, nested at L2/L3)."""
    ids = [row["id"] for row in projection.get("wps", [])]
    for milestone in projection["milestones"]:
        ids.extend(row["id"] for row in milestone.get("wps", []))
    return ids


class CaveatAttachTests(HandlerTestCase):
    def test_attach_to_wp_returns_open_caveat_and_bumps_revision_once(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        before = self.revision()
        result = self.payload("roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "risk", "text": "flaky"})
        caveat = result["caveat"]
        self.assertEqual(caveat["wp_id"], wp_id)
        self.assertIsNone(caveat["milestone_id"])
        self.assertEqual(caveat["kind"], "risk")
        self.assertEqual(caveat["text"], "flaky")
        self.assertEqual(caveat["state"], "open")
        self.assertIsNone(caveat["resolved_revision"])
        self.assertEqual(caveat["created_revision"], before + 1)
        self.assertEqual(result["revision"], before + 1)
        self.assertEqual(self.revision(), before + 1)
        self.assertEqual(result["row"]["id"], wp_id)

    def test_attach_to_milestone_uses_the_milestone_as_owner(self) -> None:
        milestone_id = self.add_milestone()
        result = self.payload(
            "roadmap_caveat", {"action": "attach", "id": milestone_id, "kind": "note", "text": "context"}
        )
        self.assertEqual(result["caveat"]["milestone_id"], milestone_id)
        self.assertIsNone(result["caveat"]["wp_id"])
        self.assertEqual(result["row"]["id"], milestone_id)

    def test_every_kind_is_accepted(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        for kind in ("blocker", "risk", "note"):
            with self.subTest(kind=kind):
                result = self.payload("roadmap_caveat", {"action": "attach", "id": wp_id, "kind": kind, "text": kind})
                self.assertEqual(result["caveat"]["kind"], kind)

    def test_text_boundaries_are_one_to_500_characters(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        for text in ("x", "x" * TEXT_MAX):
            with self.subTest(length=len(text)):
                result = self.payload("roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "note", "text": text})
                self.assertEqual(result["caveat"]["text"], text)

    def test_text_over_500_characters_is_invalid_input_and_writes_nothing(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        before = self.revision()
        error = self.failure(
            "roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "note", "text": "x" * (TEXT_MAX + 1)}
        )
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "text")
        self.assertEqual(self.revision(), before)

    def test_empty_missing_or_non_string_text_is_invalid_input(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        bad_texts: list[Any] = ["", 5, None]
        for text in bad_texts:
            with self.subTest(text=text):
                arguments: dict[str, Any] = {"action": "attach", "id": wp_id, "kind": "note"}
                if text is not None:
                    arguments["text"] = text
                error = self.failure("roadmap_caveat", arguments)
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], "text")

    def test_kind_outside_the_enumeration_is_invalid_input(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        before = self.revision()
        error = self.failure("roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "critical", "text": "x"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "kind")
        self.assertEqual(self.revision(), before)

    def test_unknown_milestone_owner_is_unknown_id(self) -> None:
        before = self.revision()
        error = self.failure("roadmap_caveat", {"action": "attach", "id": "M9", "kind": "note", "text": "x"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})
        self.assertEqual(self.revision(), before)

    def test_unknown_wp_owner_is_unknown_id(self) -> None:
        self.add_milestone()
        before = self.revision()
        error = self.failure("roadmap_caveat", {"action": "attach", "id": "M1.WP9", "kind": "note", "text": "x"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": "M1.WP9", "role": "target"})
        self.assertEqual(self.revision(), before)

    def test_malformed_owner_id_is_invalid_input(self) -> None:
        for owner in ("wp1", "M1.WP", "M", ""):
            with self.subTest(owner=owner):
                error = self.failure("roadmap_caveat", {"action": "attach", "id": owner, "kind": "note", "text": "x"})
                self.assertEqual(error["code"], "invalid_input")

    def test_attach_without_owner_or_with_caveat_id_is_invalid_input(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        self.assertEqual(
            self.failure("roadmap_caveat", {"action": "attach", "kind": "note", "text": "x"})["code"],
            "invalid_input",
        )
        error = self.failure(
            "roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "note", "text": "x", "caveat_id": 1}
        )
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "caveat_id")

    def test_missing_or_unknown_action_is_invalid_input(self) -> None:
        self.assertEqual(self.failure("roadmap_caveat", {"id": "M1"})["code"], "invalid_input")
        self.assertEqual(self.failure("roadmap_caveat", {"action": "close"})["code"], "invalid_input")

    def test_invalid_level_is_invalid_input(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        error = self.failure("roadmap_caveat", {"action": "attach", "id": wp_id, "kind": "note", "text": "x", "level": "L9"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertIn(LEVEL_REASON, error["message"] + str(error["details"]))


class CaveatUpdateAndResolveTests(HandlerTestCase):
    def attach(self, owner_id: str, kind: str = "blocker", text: str = "waiting on vendor") -> int:
        return self.payload("roadmap_caveat", {"action": "attach", "id": owner_id, "kind": kind, "text": text})[
            "caveat"
        ]["id"]

    def test_update_changes_kind_and_text_and_stays_open(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, kind="blocker", text="old")
        before = self.revision()
        result = self.payload(
            "roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "kind": "risk", "text": "new"}
        )
        caveat = result["caveat"]
        self.assertEqual(caveat["id"], caveat_id)
        self.assertEqual(caveat["kind"], "risk")
        self.assertEqual(caveat["text"], "new")
        self.assertEqual(caveat["state"], "open")
        self.assertIsNone(caveat["resolved_revision"])
        self.assertEqual(result["revision"], before + 1)
        self.assertEqual(self.revision(), before + 1)

    def test_text_only_update_keeps_the_kind(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, kind="risk", text="old")
        caveat = self.payload("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "text": "new"})["caveat"]
        self.assertEqual(caveat["kind"], "risk")
        self.assertEqual(caveat["text"], "new")

    def test_kind_only_update_keeps_the_text(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, kind="risk", text="keep me")
        caveat = self.payload("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "kind": "note"})["caveat"]
        self.assertEqual(caveat["kind"], "note")
        self.assertEqual(caveat["text"], "keep me")

    def test_update_with_neither_kind_nor_text_is_invalid_input(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id)
        before = self.revision()
        error = self.failure("roadmap_caveat", {"action": "update", "caveat_id": caveat_id})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(self.revision(), before)

    def test_update_text_over_500_characters_is_invalid_input_and_keeps_old_text(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, text="original")
        before = self.revision()
        error = self.failure("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "text": "x" * (TEXT_MAX + 1)})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(self.revision(), before)
        again = self.payload("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "kind": "blocker"})
        self.assertEqual(again["caveat"]["text"], "original")

    def test_caveat_id_must_be_a_positive_integer(self) -> None:
        for bad in (0, -1, "1", True, 1.5):
            with self.subTest(caveat_id=bad):
                error = self.failure("roadmap_caveat", {"action": "resolve", "caveat_id": bad})
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], "caveat_id")

    def test_missing_caveat_id_is_invalid_input(self) -> None:
        self.assertEqual(self.failure("roadmap_caveat", {"action": "resolve"})["code"], "invalid_input")

    def test_unknown_caveat_id_is_unknown_id_for_update_and_resolve(self) -> None:
        self.add_milestone()
        before = self.revision()
        for action, arguments in (
            ("update", {"kind": "note"}),
            ("resolve", {}),
        ):
            with self.subTest(action=action):
                error = self.failure("roadmap_caveat", {"action": action, "caveat_id": 999, **arguments})
                self.assertEqual(error["code"], "unknown_id")
                self.assertEqual(error["details"]["entity"], "caveat")
                self.assertEqual(error["details"]["id"], 999)
        self.assertEqual(self.revision(), before)

    def test_resolve_sets_resolved_revision_to_the_new_revision(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id)
        before = self.revision()
        result = self.payload("roadmap_caveat", {"action": "resolve", "caveat_id": caveat_id})
        caveat = result["caveat"]
        self.assertEqual(caveat["state"], "resolved")
        self.assertEqual(result["revision"], before + 1)
        self.assertEqual(caveat["resolved_revision"], result["revision"])
        self.assertEqual(caveat["resolved_revision"], self.revision())
        self.assertEqual(result["row"]["id"], wp_id)

    def test_resolve_on_a_milestone_caveat_reports_the_milestone_row(self) -> None:
        milestone_id = self.add_milestone()
        caveat_id = self.attach(milestone_id, kind="risk")
        result = self.payload("roadmap_caveat", {"action": "resolve", "caveat_id": caveat_id})
        self.assertEqual(result["row"]["id"], milestone_id)
        self.assertEqual(result["caveat"]["milestone_id"], milestone_id)

    def test_resolved_caveat_refuses_resolve_update_and_kind_change(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id)
        self.payload("roadmap_caveat", {"action": "resolve", "caveat_id": caveat_id})
        before = self.revision()

        again = self.failure("roadmap_caveat", {"action": "resolve", "caveat_id": caveat_id})
        self.assertEqual(again["code"], "illegal_transition")
        self.assertEqual(again["details"]["from"], "resolved")
        self.assertEqual(again["details"]["to"], "resolved")

        text_change = self.failure("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "text": "edited"})
        self.assertEqual(text_change["code"], "illegal_transition")
        self.assertEqual(text_change["details"]["from"], "resolved")
        self.assertEqual(text_change["details"]["to"], "open")

        kind_change = self.failure("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "kind": "note"})
        self.assertEqual(kind_change["code"], "illegal_transition")
        self.assertEqual(self.revision(), before)

    def test_open_blocker_gates_done_until_it_is_resolved(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, kind="blocker")

        before = self.revision()
        error = self.failure("roadmap_status", {"id": wp_id, "status": "done"})
        self.assertEqual(error["code"], "gate_failed")
        self.assertEqual(error["details"]["failed"], [{"gate": "open_blocker", "ids": [caveat_id]}])
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.wp_rows()[wp_id]["status"], "todo")

        self.payload("roadmap_caveat", {"action": "resolve", "caveat_id": caveat_id})
        self.set_status(wp_id, "done")
        self.assertEqual(self.wp_rows()[wp_id]["status"], "done")

    def test_blocker_downgraded_to_note_no_longer_gates_done(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        caveat_id = self.attach(wp_id, kind="blocker")
        self.payload("roadmap_caveat", {"action": "update", "caveat_id": caveat_id, "kind": "note"})
        self.set_status(wp_id, "done")
        self.assertEqual(self.wp_rows()[wp_id]["status"], "done")

    def test_risk_caveat_never_gates_done(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        self.attach(wp_id, kind="risk")
        self.set_status(wp_id, "done")
        self.assertEqual(self.wp_rows()[wp_id]["status"], "done")


class QueryTests(HandlerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.m1 = self.add_milestone("First")
        self.wp1 = self.add_wp(self.m1, "one")
        self.wp2 = self.add_wp(self.m1, "two")
        self.m2 = self.add_milestone("Second")
        self.wp3 = self.add_wp(self.m2, "three")

    def test_every_level_is_accepted_and_echoed(self) -> None:
        for level in LEVELS:
            with self.subTest(level=level):
                result = self.payload("roadmap_query", {"level": level})
                self.assertEqual(result["level"], level)
                self.assertEqual(result["revision"], self.revision())
                self.assertEqual(sorted(_wp_ids(result)), sorted([self.wp1, self.wp2, self.wp3]))

    def test_flat_wps_at_l0_and_l1_nested_at_l2_and_l3(self) -> None:
        for level in ("L0", "L1"):
            with self.subTest(level=level):
                result = self.payload("roadmap_query", {"level": level})
                self.assertEqual(sorted(row["id"] for row in result["wps"]), sorted([self.wp1, self.wp2, self.wp3]))
        for level in ("L2", "L3"):
            with self.subTest(level=level):
                result = self.payload("roadmap_query", {"level": level})
                self.assertNotIn("wps", result)
                first = next(m for m in result["milestones"] if m["id"] == self.m1)
                self.assertEqual([row["id"] for row in first["wps"]], [self.wp1, self.wp2])

    def test_default_level_is_l1(self) -> None:
        self.assertEqual(self.payload("roadmap_query")["level"], "L1")

    def test_invalid_level_is_invalid_input(self) -> None:
        error = self.failure("roadmap_query", {"level": "L4"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertIn(LEVEL_REASON, error["message"] + str(error["details"]))

    def test_query_by_milestone_id_keeps_only_that_milestone_and_its_wps(self) -> None:
        result = self.payload("roadmap_query", {"id": self.m1})
        self.assertEqual([m["id"] for m in result["milestones"]], [self.m1])
        self.assertEqual(sorted(_wp_ids(result)), sorted([self.wp1, self.wp2]))

    def test_query_by_wp_id_keeps_its_milestone_and_only_that_wp(self) -> None:
        result = self.payload("roadmap_query", {"id": self.wp2, "level": "L2"})
        self.assertEqual([m["id"] for m in result["milestones"]], [self.m1])
        self.assertEqual([row["id"] for row in result["milestones"][0]["wps"]], [self.wp2])

    def test_query_by_wp_id_at_flat_level(self) -> None:
        result = self.payload("roadmap_query", {"id": self.wp3, "level": "L0"})
        self.assertEqual([row["id"] for row in result["wps"]], [self.wp3])
        self.assertEqual([m["id"] for m in result["milestones"]], [self.m2])

    def test_unknown_milestone_or_wp_id_is_unknown_id(self) -> None:
        error = self.failure("roadmap_query", {"id": "M9"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})
        error = self.failure("roadmap_query", {"id": "M1.WP9"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": "M1.WP9", "role": "target"})

    def test_malformed_id_is_invalid_input(self) -> None:
        for bad in ("wp1", "M1.WP", "x"):
            with self.subTest(id=bad):
                self.assertEqual(self.failure("roadmap_query", {"id": bad})["code"], "invalid_input")

    def test_query_by_status_keeps_matching_wps_and_their_milestones(self) -> None:
        self.set_status(self.wp1, "done")
        done = self.payload("roadmap_query", {"status": "done"})
        self.assertEqual(_wp_ids(done), [self.wp1])
        self.assertEqual([m["id"] for m in done["milestones"]], [self.m1])

        todo = self.payload("roadmap_query", {"status": "todo"})
        self.assertEqual(sorted(_wp_ids(todo)), sorted([self.wp2, self.wp3]))

    def test_status_outside_the_enumeration_is_invalid_input(self) -> None:
        error = self.failure("roadmap_query", {"status": "finished"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "status")

    def test_id_and_status_combine(self) -> None:
        self.set_status(self.wp1, "done")
        result = self.payload("roadmap_query", {"id": self.m1, "status": "done"})
        self.assertEqual([m["id"] for m in result["milestones"]], [self.m1])
        self.assertEqual(_wp_ids(result), [self.wp1])

    def test_query_is_read_only(self) -> None:
        before = self.revision()
        self.payload("roadmap_query", {"level": "L3"})
        self.payload("roadmap_query", {"id": self.m1})
        self.assertEqual(self.revision(), before)

    def test_unknown_argument_is_invalid_input(self) -> None:
        error = self.failure("roadmap_query", {"ready": True})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "ready")


if __name__ == "__main__":
    import unittest

    unittest.main()
