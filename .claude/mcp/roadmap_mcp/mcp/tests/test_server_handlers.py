"""Handler tests for the roadmap MCP server: roadmap_poll, roadmap_status, roadmap_add, roadmap_plan (M4 WP6).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Each test owns a temporary database. store.STORE_PATH is patched to that file for the duration of the test, so the
server's own connect() call opens the temporary database and never the real roadmap.db. Requests go through
server.handle_message as tools/call messages, the same path a client uses; responses are decoded from the JSON
envelope. Writes made directly to the store are limited to caveats, because the caveat tool is published by a
separate work package. Error codes and details are written out from docs/roadmap-mcp-errors-caveats.md and the
engine's gate and cycle catalogue, not read from server.py. Temporary directories are created under the path in
the ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import server  # noqa: E402
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
LEVEL_REASON = "must be one of L0, L1, L2, L3"


class HandlerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-handler-test-", dir=scratch)
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self.db_path = Path(self.tmp_dir) / "roadmap.db"
        patcher = mock.patch.object(store, "STORE_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- request helpers -------------------------------------------------------------------------------------

    def call(self, name: str, arguments: Any = None) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        self.assertIsNotNone(response)
        self.assertIn("result", response)
        return response["result"]

    def payload(self, name: str, arguments: Any = None) -> dict[str, Any]:
        result = self.call(name, arguments)
        self.assertIs(result["isError"], False, msg=result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    def failure(self, name: str, arguments: Any = None) -> dict[str, Any]:
        result = self.call(name, arguments)
        self.assertIs(result["isError"], True)
        envelope = json.loads(result["content"][0]["text"])
        self.assertIs(envelope["ok"], False)
        return envelope["error"]

    def poll(self, arguments: Any = None) -> dict[str, Any]:
        return self.payload("roadmap_poll", arguments)

    def revision(self) -> int:
        return self.poll()["revision"]

    def add_milestone(self, title: str = "Foundations", **extra: Any) -> str:
        arguments = {"entity": "milestone", "title": title, "mtype": "build", **extra}
        return self.payload("roadmap_add", arguments)["row"]["id"]

    def add_wp(self, milestone_id: str, title: str = "Work", **extra: Any) -> str:
        arguments = {
            "entity": "wp",
            "title": title,
            "milestone_id": milestone_id,
            "wp_kind": "build",
            "depth": "surface",
            **extra,
        }
        return self.payload("roadmap_add", arguments)["row"]["id"]

    def set_status(self, id_: str, status: str, **extra: Any) -> dict[str, Any]:
        return self.payload("roadmap_status", {"id": id_, "status": status, **extra})

    def insert_caveat(self, kind: str, *, wp_id: str | None = None, milestone_id: str | None = None) -> int:
        conn = store.connect(self.db_path)
        try:
            return store.insert_caveat(conn, kind=kind, text=f"{kind} caveat", wp_id=wp_id, milestone_id=milestone_id).id
        finally:
            conn.close()

    def wp_rows(self, level: str = "L2") -> dict[str, dict[str, Any]]:
        """Every WP row keyed by ID, whatever the level's layout (flat at L0/L1, nested at L2/L3)."""
        projection = self.poll({"level": level})
        rows: dict[str, dict[str, Any]] = {}
        for row in projection.get("wps", []):
            rows[row["id"]] = row
        for milestone in projection["milestones"]:
            for row in milestone.get("wps", []):
                rows[row["id"]] = row
        return rows


class PollTests(HandlerTestCase):
    def test_empty_store_polls_at_revision_zero(self) -> None:
        self.assertEqual(
            self.poll(),
            {"ok": True, "level": "L1", "revision": 0, "ready": [], "milestones": [], "wps": []},
        )

    def test_default_level_is_l1(self) -> None:
        milestone_id = self.add_milestone("Foundations")
        self.add_wp(milestone_id)
        projection = self.poll()
        self.assertEqual(projection["level"], "L1")
        self.assertEqual(projection["milestones"][0]["title"], "Foundations")
        self.assertNotIn("depends_on", projection["milestones"][0])
        self.assertNotIn("depends_on", projection["wps"][0])

    def test_explicit_level_shapes_the_projection(self) -> None:
        milestone_id = self.add_milestone("Foundations")
        wp_id = self.add_wp(milestone_id)

        l0 = self.poll({"level": "L0"})
        self.assertEqual(l0["level"], "L0")
        self.assertEqual(l0["milestones"], [{"id": milestone_id, "status": "planned"}])
        self.assertEqual(l0["wps"], [{"id": wp_id, "status": "todo"}])

        l2 = self.poll({"level": "L2"})
        self.assertNotIn("wps", l2)
        self.assertEqual([row["id"] for row in l2["milestones"][0]["wps"]], [wp_id])

        l3 = self.poll({"level": "L3"})
        self.assertIn("updated_revision", l3["milestones"][0])
        self.assertIn("updated_revision", l3["milestones"][0]["wps"][0])

    def test_invalid_level_is_invalid_input(self) -> None:
        for level in ("L4", "l1", "", 1, None):
            with self.subTest(level=level):
                error = self.failure("roadmap_poll", {"level": level})
                self.assertEqual(error["code"], "invalid_input")
                self.assertIs(error["retryable"], False)
                self.assertEqual(error["details"], {"field": "level", "reason": LEVEL_REASON})

    def test_unknown_argument_is_invalid_input(self) -> None:
        error = self.failure("roadmap_poll", {"since": 3})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"], {"field": "since", "reason": "unknown argument"})

    def test_ready_set_follows_todo_status_and_dependencies(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second", depends_on=[first])
        self.assertEqual(self.poll()["ready"], [first])

        self.set_status(first, "done")
        self.assertEqual(self.poll()["ready"], [second])

        self.set_status(second, "dropped")
        self.assertEqual(self.poll()["ready"], [])

    def test_blocked_wp_is_not_ready(self) -> None:
        milestone_id = self.add_milestone()
        wp_id = self.add_wp(milestone_id)
        self.set_status(wp_id, "blocked")
        self.assertEqual(self.poll()["ready"], [])

    def test_revision_advances_on_writes_and_not_on_reads_or_failed_writes(self) -> None:
        start = self.revision()
        self.assertEqual(self.revision(), start)

        milestone_id = self.add_milestone()
        after_add = self.revision()
        self.assertGreater(after_add, start)
        self.assertEqual(self.revision(), after_add)

        self.failure("roadmap_add", {"entity": "wp", "title": "Orphan", "milestone_id": "M9",
                                     "wp_kind": "build", "depth": "surface"})
        self.assertEqual(self.revision(), after_add)

        self.set_status(milestone_id, "in-progress")
        self.assertGreater(self.revision(), after_add)


class StatusTests(HandlerTestCase):
    def test_wp_to_done_without_caveats_passes_gate_with_no_warnings(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        before = self.revision()
        response = self.set_status(wp_id, "done")
        self.assertEqual(response["gate"], {"result": "pass", "warnings": []})
        self.assertEqual(response["row"]["id"], wp_id)
        self.assertEqual(response["row"]["status"], "done")
        self.assertEqual(response["revision"], self.revision())
        self.assertGreater(response["revision"], before)

    def test_transition_without_gate_reports_null_gate(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        self.assertIsNone(self.set_status(wp_id, "blocked")["gate"])
        self.assertIsNone(self.set_status(wp_id, "todo")["gate"])

    def test_done_wp_can_be_reopened(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        self.set_status(wp_id, "done")
        self.assertEqual(self.set_status(wp_id, "todo")["row"]["status"], "todo")

    def test_done_to_blocked_is_illegal_transition(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        self.set_status(wp_id, "done")
        error = self.failure("roadmap_status", {"id": wp_id, "status": "blocked"})
        self.assertEqual(error["code"], "illegal_transition")
        self.assertIs(error["retryable"], False)
        self.assertEqual(error["details"]["entity"], "wp")
        self.assertEqual(error["details"]["id"], wp_id)
        self.assertEqual(error["details"]["from"], "done")
        self.assertEqual(error["details"]["to"], "blocked")
        self.assertEqual(self.poll({"level": "L0"})["wps"][0]["status"], "done")

    def test_milestone_transitions_follow_the_milestone_table(self) -> None:
        milestone_id = self.add_milestone()
        self.assertEqual(self.set_status(milestone_id, "in-progress")["row"]["status"], "in-progress")
        self.assertIsNone(self.set_status(milestone_id, "planned")["gate"])
        self.assertEqual(self.set_status(milestone_id, "blocked")["row"]["status"], "blocked")
        error = self.failure("roadmap_status", {"id": milestone_id, "status": "done"})
        self.assertEqual(error["code"], "illegal_transition")
        self.assertEqual(error["details"]["entity"], "milestone")
        self.assertEqual(error["details"]["from"], "blocked")

    def test_milestone_cannot_jump_to_done_from_planned(self) -> None:
        milestone_id = self.add_milestone()
        error = self.failure("roadmap_status", {"id": milestone_id, "status": "done"})
        self.assertEqual(error["code"], "illegal_transition")
        self.assertEqual(error["details"]["from"], "planned")
        self.assertEqual(error["details"]["to"], "done")

    def test_status_must_belong_to_the_kind_of_the_id(self) -> None:
        milestone_id = self.add_milestone()
        wp_id = self.add_wp(milestone_id)
        for id_, status in ((wp_id, "planned"), (wp_id, "in-progress"), (milestone_id, "todo")):
            with self.subTest(id=id_, status=status):
                error = self.failure("roadmap_status", {"id": id_, "status": status})
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], "status")

    def test_malformed_id_is_invalid_input(self) -> None:
        for id_ in ("X1", "M1.X2", "", "m1"):
            with self.subTest(id=id_):
                error = self.failure("roadmap_status", {"id": id_, "status": "done"})
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], "id")

    def test_missing_or_unknown_arguments_are_invalid_input(self) -> None:
        self.assertEqual(self.failure("roadmap_status", {"status": "done"})["details"],
                         {"field": "id", "reason": "is required"})
        self.assertEqual(self.failure("roadmap_status", {"id": "M1.WP1"})["details"],
                         {"field": "status", "reason": "is required"})
        self.assertEqual(self.failure("roadmap_status", {"id": "M1.WP1", "status": "done", "x": 1})["details"],
                         {"field": "x", "reason": "unknown argument"})

    def test_unknown_wp_is_unknown_id(self) -> None:
        error = self.failure("roadmap_status", {"id": "M1.WP9", "status": "done"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertIs(error["retryable"], False)
        self.assertEqual(error["details"], {"entity": "wp", "id": "M1.WP9", "role": "target"})

    def test_unknown_milestone_is_unknown_id(self) -> None:
        error = self.failure("roadmap_status", {"id": "M9", "status": "in-progress"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})

    def test_unmet_dependency_fails_done_gate_and_writes_nothing(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second", depends_on=[first])
        before = self.revision()
        error = self.failure("roadmap_status", {"id": second, "status": "done"})
        self.assertEqual(error["code"], "gate_failed")
        self.assertEqual(error["details"]["id"], second)
        self.assertEqual(error["details"]["failed"], [{"gate": "unmet_dependency", "ids": [first]}])
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.wp_rows()[second]["status"], "todo")

    def test_completed_dependency_satisfies_done_gate(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second", depends_on=[first])
        self.set_status(first, "done")
        self.assertEqual(self.set_status(second, "done")["gate"], {"result": "pass", "warnings": []})

    def test_open_blocker_fails_done_gate_and_writes_nothing(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        blocker_id = self.insert_caveat("blocker", wp_id=wp_id)
        before = self.revision()
        error = self.failure("roadmap_status", {"id": wp_id, "status": "done"})
        self.assertEqual(error["code"], "gate_failed")
        self.assertEqual(error["details"]["failed"], [{"gate": "open_blocker", "ids": [blocker_id]}])
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.wp_rows()[wp_id]["status"], "todo")

    def test_open_risk_and_note_pass_done_gate_with_warnings(self) -> None:
        wp_id = self.add_wp(self.add_milestone())
        risk_id = self.insert_caveat("risk", wp_id=wp_id)
        note_id = self.insert_caveat("note", wp_id=wp_id)
        response = self.set_status(wp_id, "done")
        self.assertEqual(response["gate"]["result"], "pass")
        warnings = response["gate"]["warnings"]
        self.assertCountEqual(warnings, [{"caveat_id": risk_id, "kind": "risk"}, {"caveat_id": note_id, "kind": "note"}])
        self.assertEqual(self.wp_rows()[wp_id]["status"], "done")

    def test_blocker_on_another_wp_does_not_fail_the_gate(self) -> None:
        milestone_id = self.add_milestone()
        wp_id = self.add_wp(milestone_id, "Clean")
        other = self.add_wp(milestone_id, "Blocked")
        self.insert_caveat("blocker", wp_id=other)
        self.assertEqual(self.set_status(wp_id, "done")["gate"]["result"], "pass")


class AddTests(HandlerTestCase):
    def test_milestones_take_sequential_short_ids(self) -> None:
        self.assertEqual(self.add_milestone("First"), "M1")
        self.assertEqual(self.add_milestone("Second"), "M2")
        projection = self.poll()
        self.assertEqual([m["id"] for m in projection["milestones"]], ["M1", "M2"])

    def test_milestone_response_row_reflects_arguments(self) -> None:
        response = self.payload("roadmap_add", {"entity": "milestone", "title": "Foundations", "mtype": "audit",
                                                "description": "base layer", "level": "L2"})
        self.assertEqual(response["level"], "L2")
        self.assertEqual(response["row"]["id"], "M1")
        self.assertEqual(response["row"]["status"], "planned")
        self.assertEqual(response["row"]["title"], "Foundations")
        self.assertEqual(response["row"]["mtype"], "audit")
        self.assertEqual(response["row"]["description"], "base layer")
        self.assertEqual(response["revision"], self.revision())

    def test_fix_milestone_uses_the_long_series(self) -> None:
        self.assertEqual(self.add_milestone("Hotfix", milestone_kind="fix"), "M1000")
        self.assertEqual(self.add_milestone("Regular"), "M1")

    def test_wp_ids_are_sequential_within_each_milestone(self) -> None:
        first_milestone = self.add_milestone("First")
        second_milestone = self.add_milestone("Second")
        self.assertEqual(self.add_wp(first_milestone, "A"), "M1.WP1")
        self.assertEqual(self.add_wp(first_milestone, "B"), "M1.WP2")
        self.assertEqual(self.add_wp(second_milestone, "C"), "M2.WP1")

    def test_wp_defaults_to_todo_and_stores_its_fields(self) -> None:
        milestone_id = self.add_milestone()
        response = self.payload("roadmap_add", {"entity": "wp", "title": "Build it", "milestone_id": milestone_id,
                                                "wp_kind": "review", "depth": "full", "scope": "parser",
                                                "calls": 3, "level": "L3"})
        row = response["row"]
        self.assertEqual(row["id"], "M1.WP1")
        self.assertEqual(row["status"], "todo")
        self.assertEqual(row["kind"], "review")
        self.assertEqual(row["depth"], "full")
        self.assertEqual(row["scope"], "parser")
        self.assertEqual(row["calls"], 3)
        self.assertEqual(row["milestone_id"], milestone_id)

    def test_milestone_depends_on_existing_milestone(self) -> None:
        first = self.add_milestone("First")
        second = self.add_milestone("Second", depends_on=[first], level="L2")
        self.assertEqual(self.payload("roadmap_poll", {"level": "L2"})["milestones"][1]["depends_on"], [first])
        self.assertEqual(second, "M2")

    def test_milestone_depends_on_unknown_milestone_writes_nothing(self) -> None:
        error = self.failure("roadmap_add", {"entity": "milestone", "title": "Orphan", "mtype": "build",
                                             "depends_on": ["M9"]})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "dependency"})
        self.assertEqual(self.poll()["milestones"], [])

    def test_wp_depends_on_unknown_wp_writes_nothing(self) -> None:
        milestone_id = self.add_milestone()
        before = self.revision()
        error = self.failure("roadmap_add", {"entity": "wp", "title": "Orphan", "milestone_id": milestone_id,
                                             "wp_kind": "build", "depth": "surface", "depends_on": ["M1.WP9"]})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": "M1.WP9", "role": "dependency"})
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.wp_rows(), {})

    def test_wp_depends_on_existing_wp(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second", depends_on=[first])
        self.assertEqual(self.wp_rows()[second]["depends_on"], [first])

    def test_duplicate_dependency_is_invalid_input(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        error = self.failure("roadmap_add", {"entity": "wp", "title": "Dup", "milestone_id": milestone_id,
                                             "wp_kind": "build", "depth": "surface", "depends_on": [first, first]})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "depends_on")

    def test_wp_into_unknown_milestone_is_unknown_id(self) -> None:
        error = self.failure("roadmap_add", {"entity": "wp", "title": "Orphan", "milestone_id": "M9",
                                             "wp_kind": "build", "depth": "surface"})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})

    def test_wp_title_is_limited_to_60_characters(self) -> None:
        milestone_id = self.add_milestone()
        self.assertEqual(self.add_wp(milestone_id, "x" * 60), "M1.WP1")
        error = self.failure("roadmap_add", {"entity": "wp", "title": "x" * 61, "milestone_id": milestone_id,
                                             "wp_kind": "build", "depth": "surface"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"], {"field": "title", "reason": "must be at most 60 characters"})

    def test_empty_or_missing_title_is_invalid_input(self) -> None:
        error = self.failure("roadmap_add", {"entity": "milestone", "title": "", "mtype": "build"})
        self.assertEqual(error["details"], {"field": "title", "reason": "must be a non-empty string"})
        error = self.failure("roadmap_add", {"entity": "milestone", "mtype": "build"})
        self.assertEqual(error["details"], {"field": "title", "reason": "is required"})

    def test_invalid_enum_values_are_rejected_by_field(self) -> None:
        milestone_id = self.add_milestone()
        cases = (
            ({"entity": "milestone", "title": "M", "mtype": "feature"}, "mtype"),
            ({"entity": "milestone", "title": "M", "mtype": "build", "milestone_kind": "big"}, "milestone_kind"),
            ({"entity": "wp", "title": "W", "milestone_id": milestone_id, "wp_kind": "design", "depth": "surface"},
             "wp_kind"),
            ({"entity": "wp", "title": "W", "milestone_id": milestone_id, "wp_kind": "build", "depth": "deep"},
             "depth"),
            ({"entity": "epic", "title": "E"}, "entity"),
            ({"title": "No entity"}, "entity"),
        )
        for arguments, field in cases:
            with self.subTest(field=field, arguments=arguments):
                error = self.failure("roadmap_add", arguments)
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], field)

    def test_fields_belonging_to_the_other_entity_are_rejected(self) -> None:
        error = self.failure("roadmap_add", {"entity": "milestone", "title": "M", "mtype": "build",
                                             "milestone_id": "M1"})
        self.assertEqual(error["details"], {"field": "milestone_id", "reason": "unknown argument"})

    def test_negative_calls_is_invalid_input(self) -> None:
        milestone_id = self.add_milestone()
        error = self.failure("roadmap_add", {"entity": "wp", "title": "W", "milestone_id": milestone_id,
                                             "wp_kind": "build", "depth": "surface", "calls": -1})
        self.assertEqual(error["details"]["field"], "calls")

    def test_wp_missing_required_milestone_id_is_invalid_input(self) -> None:
        error = self.failure("roadmap_add", {"entity": "wp", "title": "W", "wp_kind": "build", "depth": "surface"})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"], {"field": "milestone_id", "reason": "is required"})


class PlanTests(HandlerTestCase):
    def test_plan_appends_wps_in_order_and_returns_touched_rows(self) -> None:
        self.add_milestone("Foundations")
        response = self.payload("roadmap_plan", {"id": "M1", "wps": [
            {"title": "Parser", "wp_kind": "build", "depth": "full"},
            {"title": "Docs", "wp_kind": "audit", "depth": "surface", "scope": "readme"},
        ]})
        self.assertEqual([row["id"] for row in response["rows"]], ["M1", "M1.WP1", "M1.WP2"])
        self.assertEqual(response["revision"], self.revision())
        self.assertEqual(sorted(self.wp_rows()), ["M1.WP1", "M1.WP2"])

    def test_plan_wp_dependencies_are_stored(self) -> None:
        self.add_milestone()
        self.payload("roadmap_plan", {"id": "M1", "level": "L2", "wps": [
            {"title": "A", "wp_kind": "build", "depth": "surface"},
            {"title": "B", "wp_kind": "build", "depth": "surface", "depends_on": ["M1.WP1"]},
        ]})
        self.assertEqual(self.wp_rows()["M1.WP2"]["depends_on"], ["M1.WP1"])

    def test_plan_wp_may_depend_on_a_later_wp_of_the_same_call(self) -> None:
        self.add_milestone()
        self.payload("roadmap_plan", {"id": "M1", "wps": [
            {"title": "A", "wp_kind": "build", "depth": "surface", "depends_on": ["M1.WP2"]},
            {"title": "B", "wp_kind": "build", "depth": "surface"},
        ]})
        rows = self.wp_rows()
        self.assertEqual(rows["M1.WP1"]["depends_on"], ["M1.WP2"])
        self.assertEqual(rows["M1.WP2"]["depends_on"], [])

    def test_plan_milestone_depends_on_replaces_the_full_edge_set(self) -> None:
        self.add_milestone("One")
        self.add_milestone("Two")
        self.add_milestone("Three", depends_on=["M1", "M2"])
        self.payload("roadmap_plan", {"id": "M3", "depends_on": ["M1"]})
        projection = self.poll({"level": "L2"})
        self.assertEqual(projection["milestones"][2]["depends_on"], ["M1"])

    def test_plan_wp_updates_change_scope_and_dependencies(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second")
        third = self.add_wp(milestone_id, "Third", depends_on=[first])
        response = self.payload("roadmap_plan", {"id": milestone_id, "wp_updates": [
            {"id": third, "scope": "new scope", "depends_on": [second]},
        ]})
        self.assertEqual([row["id"] for row in response["rows"]], [milestone_id, third])
        row = self.wp_rows()[third]
        self.assertEqual(row["scope"], "new scope")
        self.assertEqual(row["depends_on"], [second])

    def test_plan_wp_update_with_empty_depends_on_removes_edges(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        second = self.add_wp(milestone_id, "Second", depends_on=[first])
        self.payload("roadmap_plan", {"id": milestone_id, "wp_updates": [{"id": second, "depends_on": []}]})
        self.assertEqual(self.wp_rows()[second]["depends_on"], [])

    def test_plan_wp_update_for_wp_of_another_milestone_is_unknown_id(self) -> None:
        self.add_milestone("One")
        other = self.add_wp(self.add_milestone("Two"))
        error = self.failure("roadmap_plan", {"id": "M1", "wp_updates": [{"id": other, "scope": "x"}]})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": other, "role": "target"})

    def test_wp_dependency_cycle_is_rejected_with_no_writes(self) -> None:
        milestone_id = self.add_milestone()
        first = self.add_wp(milestone_id, "First")
        self.add_wp(milestone_id, "Second", depends_on=[first])
        before = self.revision()
        error = self.failure("roadmap_plan", {"id": milestone_id,
                                              "wps": [{"title": "New", "wp_kind": "build", "depth": "surface"}],
                                              "wp_updates": [{"id": first, "depends_on": ["M1.WP2"]}]})
        self.assertEqual(error["code"], "dependency_cycle")
        self.assertEqual(error["details"]["edge"], "wp")
        cycle = error["details"]["cycle"]
        self.assertEqual(cycle[0], first)
        self.assertEqual(cycle[-1], first)
        self.assertIn("M1.WP2", cycle)
        # Nothing from the failed call is written: no new WP, no changed edge, no revision bump.
        self.assertEqual(self.revision(), before)
        self.assertEqual(sorted(self.wp_rows()), [first, "M1.WP2"])
        self.assertEqual(self.wp_rows()[first]["depends_on"], [])

    def test_milestone_dependency_cycle_is_rejected_with_no_writes(self) -> None:
        self.add_milestone("One")
        self.add_milestone("Two", depends_on=["M1"])
        before = self.revision()
        error = self.failure("roadmap_plan", {"id": "M1", "depends_on": ["M2"]})
        self.assertEqual(error["code"], "dependency_cycle")
        self.assertEqual(error["details"]["edge"], "milestone")
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.poll({"level": "L2"})["milestones"][0]["depends_on"], [])

    def test_unknown_milestone_dependency_is_unknown_id(self) -> None:
        self.add_milestone()
        error = self.failure("roadmap_plan", {"id": "M1", "depends_on": ["M9"]})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "dependency"})

    def test_unknown_wp_dependency_creates_no_wp(self) -> None:
        self.add_milestone()
        error = self.failure("roadmap_plan", {"id": "M1", "wps": [
            {"title": "A", "wp_kind": "build", "depth": "surface", "depends_on": ["M1.WP9"]},
        ]})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": "M1.WP9", "role": "dependency"})
        self.assertEqual(self.wp_rows(), {})

    def test_unknown_milestone_is_unknown_id(self) -> None:
        error = self.failure("roadmap_plan", {"id": "M9", "depends_on": []})
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})

    def test_nothing_to_plan_is_invalid_input_with_no_writes(self) -> None:
        self.add_milestone()
        before = self.revision()
        for arguments in ({"id": "M1"}, {"id": "M1", "wps": [], "wp_updates": []}):
            with self.subTest(arguments=arguments):
                error = self.failure("roadmap_plan", arguments)
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], "id")
                self.assertIn("nothing to plan", error["details"]["reason"])
        self.assertEqual(self.revision(), before)

    def test_wp_update_needs_scope_or_depends_on(self) -> None:
        milestone_id = self.add_milestone()
        wp_id = self.add_wp(milestone_id)
        error = self.failure("roadmap_plan", {"id": milestone_id, "wp_updates": [{"id": wp_id}]})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"], {"field": "wp_updates[0]", "reason": "needs scope or depends_on"})

    def test_plan_wp_title_over_60_characters_is_invalid_input(self) -> None:
        self.add_milestone()
        error = self.failure("roadmap_plan", {"id": "M1", "wps": [
            {"title": "ok", "wp_kind": "build", "depth": "surface"},
            {"title": "y" * 61, "wp_kind": "build", "depth": "surface"},
        ]})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "wps[1].title")
        self.assertEqual(self.wp_rows(), {})

    def test_plan_wp_unknown_key_and_bad_enum_are_invalid_input(self) -> None:
        self.add_milestone()
        error = self.failure("roadmap_plan", {"id": "M1", "wps": [
            {"title": "A", "wp_kind": "build", "depth": "surface", "milestone_id": "M1"},
        ]})
        self.assertEqual(error["details"], {"field": "milestone_id", "reason": "unknown argument"})
        error = self.failure("roadmap_plan", {"id": "M1", "wps": [
            {"title": "A", "wp_kind": "build", "depth": "deep"},
        ]})
        self.assertEqual(error["details"]["field"], "depth")

    def test_plan_rejects_a_milestone_id_outside_the_milestone_pattern(self) -> None:
        error = self.failure("roadmap_plan", {"id": "M1.WP1", "depends_on": []})
        self.assertEqual(error["code"], "invalid_input")
        self.assertEqual(error["details"]["field"], "id")


if __name__ == "__main__":
    unittest.main()
