"""Unit tests for the roadmap engine completion gates, caveat transition, and ready-WP solver (M3 WP3, WP4).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Expected gate conditions and their catalogue order are written out from docs/roadmap-mcp-errors-caveats.md
sections 1.4 and 3, not read from engine.py, so a wrong gate in the engine fails here. Loading follows
test_engine_core.py: the store module is registered under the name "store" before engine.py is loaded, so both
modules share one StoreError class.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# engine.py does "from store import ...", so importing engine loads the one store module named "store".
# Tests import that same module object; loading store under a second name would create a second StoreError.
import engine  # noqa: E402
import store  # noqa: E402


class WpDoneGateTests(unittest.TestCase):
    def test_all_dependencies_done_and_no_blockers_passes(self) -> None:
        self.assertIsNone(engine.check_wp_done_gate("M3.WP7", {"M3.WP4": "done", "M3.WP6": "done"}, []))

    def test_no_dependencies_and_no_blockers_passes(self) -> None:
        self.assertIsNone(engine.check_wp_done_gate("M3.WP1", {}, []))

    def test_dropped_dependency_fails_unmet_dependency(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_wp_done_gate("M3.WP7", {"M3.WP4": "done", "M3.WP6": "dropped"}, [])
        error = ctx.exception
        self.assertEqual(error.code, "gate_failed")
        self.assertFalse(error.retryable)
        self.assertEqual(
            error.details,
            {"id": "M3.WP7", "failed": [{"gate": "unmet_dependency", "ids": ["M3.WP6"]}]},
        )

    def test_todo_and_blocked_dependencies_are_unmet(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_wp_done_gate("M3.WP7", {"M3.WP4": "todo", "M3.WP6": "blocked"}, [])
        self.assertEqual(
            ctx.exception.details["failed"],
            [{"gate": "unmet_dependency", "ids": ["M3.WP4", "M3.WP6"]}],
        )

    def test_open_blocker_alone_fails_open_blocker(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_wp_done_gate("M3.WP7", {"M3.WP4": "done"}, [12, 15])
        self.assertEqual(
            ctx.exception.details,
            {"id": "M3.WP7", "failed": [{"gate": "open_blocker", "ids": [12, 15]}]},
        )

    def test_both_conditions_fail_in_catalogue_order(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_wp_done_gate("M3.WP7", {"M3.WP4": "todo"}, [9])
        error = ctx.exception
        self.assertEqual(
            error.details["failed"],
            [
                {"gate": "unmet_dependency", "ids": ["M3.WP4"]},
                {"gate": "open_blocker", "ids": [9]},
            ],
        )
        self.assertEqual(error.message, "M3.WP7 cannot be done: 2 gate conditions failed")

    def test_accepts_iterator_of_blocker_ids(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_wp_done_gate("M3.WP7", {}, iter([3]))
        self.assertEqual(ctx.exception.details["failed"], [{"gate": "open_blocker", "ids": [3]}])


class MilestoneDoneGateTests(unittest.TestCase):
    def test_done_work_complete_and_no_blockers_passes(self) -> None:
        self.assertIsNone(
            engine.check_milestone_done_gate(
                "M3",
                {"M2": "done"},
                {"M3.WP1": "done", "M3.WP2": "dropped"},
                [],
            )
        )

    def test_all_work_dropped_fails_no_done_work(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_milestone_done_gate("M3", {}, {"M3.WP1": "dropped"}, [])
        error = ctx.exception
        self.assertEqual(error.code, "gate_failed")
        self.assertEqual(
            error.details,
            {"id": "M3", "failed": [{"gate": "no_done_work", "ids": []}]},
        )

    def test_todo_work_fails_incomplete_work(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_milestone_done_gate(
                "M3",
                {},
                {"M3.WP1": "done", "M3.WP2": "todo", "M3.WP3": "blocked"},
                [],
            )
        self.assertEqual(
            ctx.exception.details["failed"],
            [{"gate": "incomplete_work", "ids": ["M3.WP2", "M3.WP3"]}],
        )

    def test_unmet_milestone_dependency_fails(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_milestone_done_gate(
                "M3",
                {"M1": "done", "M2": "in-progress"},
                {"M3.WP1": "done"},
                [],
            )
        self.assertEqual(
            ctx.exception.details["failed"],
            [{"gate": "unmet_milestone_dependency", "ids": ["M2"]}],
        )

    def test_open_blocker_on_milestone_fails_open_blocker(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_milestone_done_gate("M3", {}, {"M3.WP1": "done"}, [21])
        self.assertEqual(
            ctx.exception.details["failed"],
            [{"gate": "open_blocker", "ids": [21]}],
        )

    def test_all_conditions_fail_in_catalogue_order(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_milestone_done_gate(
                "M3",
                {"M2": "planned"},
                {"M3.WP1": "todo"},
                [7],
            )
        self.assertEqual(
            ctx.exception.details["failed"],
            [
                {"gate": "no_done_work", "ids": []},
                {"gate": "incomplete_work", "ids": ["M3.WP1"]},
                {"gate": "unmet_milestone_dependency", "ids": ["M2"]},
                {"gate": "open_blocker", "ids": [7]},
            ],
        )


class RaiseIfGateFailedTests(unittest.TestCase):
    def test_empty_list_passes(self) -> None:
        self.assertIsNone(engine._raise_if_gate_failed("M3.WP7", []))

    def test_non_empty_list_raises_gate_failed_with_count(self) -> None:
        failed = [{"gate": "open_blocker", "ids": [4]}, {"gate": "unmet_dependency", "ids": ["M3.WP1"]}]
        with self.assertRaises(engine.StoreError) as ctx:
            engine._raise_if_gate_failed("M3.WP7", failed)
        self.assertEqual(ctx.exception.code, "gate_failed")
        self.assertEqual(ctx.exception.message, "M3.WP7 cannot be done: 2 gate conditions failed")
        self.assertEqual(ctx.exception.details, {"id": "M3.WP7", "failed": failed})


class CaveatTransitionTests(unittest.TestCase):
    def test_open_to_open_same_kind_is_legal(self) -> None:
        self.assertIsNone(
            engine.check_caveat_transition(
                1, current_state="open", requested_state="open", current_kind="note", requested_kind="note"
            )
        )

    def test_open_to_resolved_is_legal(self) -> None:
        self.assertIsNone(
            engine.check_caveat_transition(
                1, current_state="open", requested_state="resolved", current_kind="blocker", requested_kind="blocker"
            )
        )

    def test_open_to_resolved_with_kind_change_is_legal(self) -> None:
        self.assertIsNone(
            engine.check_caveat_transition(
                1, current_state="open", requested_state="resolved", current_kind="blocker", requested_kind="risk"
            )
        )

    def test_open_kind_change_without_resolving_is_legal(self) -> None:
        self.assertIsNone(
            engine.check_caveat_transition(
                1, current_state="open", requested_state="open", current_kind="risk", requested_kind="blocker"
            )
        )

    def test_resolved_caveat_cannot_reopen(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_caveat_transition(
                8, current_state="resolved", requested_state="open", current_kind="blocker", requested_kind="blocker"
            )
        error = ctx.exception
        self.assertEqual(error.code, "illegal_transition")
        self.assertFalse(error.retryable)
        self.assertEqual(
            error.details,
            {"entity": "caveat", "id": 8, "from": "resolved", "to": "open"},
        )

    def test_resolved_caveat_cannot_be_resolved_again(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_caveat_transition(
                8, current_state="resolved", requested_state="resolved", current_kind="note", requested_kind="note"
            )
        self.assertEqual(ctx.exception.code, "illegal_transition")
        self.assertEqual(ctx.exception.details["from"], "resolved")
        self.assertEqual(ctx.exception.details["to"], "resolved")

    def test_resolved_caveat_cannot_change_kind(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_caveat_transition(
                8, current_state="resolved", requested_state="resolved", current_kind="note", requested_kind="risk"
            )
        self.assertEqual(ctx.exception.code, "illegal_transition")

    def test_unknown_state_is_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.check_caveat_transition(
                1, current_state="closed", requested_state="open", current_kind="note", requested_kind="note"  # type: ignore[arg-type]
            )

    def test_unknown_kind_is_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.check_caveat_transition(
                1, current_state="open", requested_state="open", current_kind="note", requested_kind="bug"  # type: ignore[arg-type]
            )


class WpSortKeyTests(unittest.TestCase):
    def test_orders_by_milestone_seq_then_wp_seq(self) -> None:
        self.assertEqual(engine._wp_sort_key("M3.WP7"), (3, 7))

    def test_milestone_1000_sorts_after_999(self) -> None:
        self.assertLess(engine._wp_sort_key("M999.WP1"), engine._wp_sort_key("M1000.WP1"))

    def test_malformed_id_raises_value_error(self) -> None:
        for bad in ("M3", "WP7", "M3.WP", "3.WP7", "M3.WP7x"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    engine._wp_sort_key(bad)


class ReadyWpIdsTests(unittest.TestCase):
    def test_todo_without_dependencies_is_ready(self) -> None:
        self.assertEqual(engine.ready_wp_ids({"M3.WP1": "todo"}, {}), ["M3.WP1"])

    def test_todo_with_all_dependencies_done_is_ready(self) -> None:
        statuses = {"M3.WP1": "done", "M3.WP2": "done", "M3.WP3": "todo"}
        depends_on = {"M3.WP3": ["M3.WP1", "M3.WP2"]}
        self.assertEqual(engine.ready_wp_ids(statuses, depends_on), ["M3.WP3"])

    def test_todo_with_an_unfinished_dependency_is_not_ready(self) -> None:
        statuses = {"M3.WP1": "todo", "M3.WP2": "todo"}
        depends_on = {"M3.WP2": ["M3.WP1"]}
        self.assertEqual(engine.ready_wp_ids(statuses, depends_on), ["M3.WP1"])

    def test_blocked_and_dropped_dependencies_are_not_done(self) -> None:
        statuses = {
            "M3.WP1": "blocked",
            "M3.WP2": "dropped",
            "M3.WP3": "todo",
            "M3.WP4": "todo",
        }
        depends_on = {"M3.WP3": ["M3.WP1"], "M3.WP4": ["M3.WP2"]}
        self.assertEqual(engine.ready_wp_ids(statuses, depends_on), [])

    def test_only_todo_status_is_ready(self) -> None:
        statuses = {"M3.WP1": "blocked", "M3.WP2": "done", "M3.WP3": "dropped"}
        self.assertEqual(engine.ready_wp_ids(statuses, {}), [])

    def test_empty_input_returns_empty_list(self) -> None:
        self.assertEqual(engine.ready_wp_ids({}, {}), [])

    def test_result_sorted_by_milestone_then_wp_seq(self) -> None:
        statuses = {
            "M1000.WP1": "todo",
            "M999.WP1": "todo",
            "M2.WP10": "todo",
            "M2.WP2": "todo",
        }
        self.assertEqual(
            engine.ready_wp_ids(statuses, {}),
            ["M2.WP2", "M2.WP10", "M999.WP1", "M1000.WP1"],
        )

    def test_dependency_without_status_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.ready_wp_ids({"M3.WP1": "todo"}, {"M3.WP1": ["M3.WP9"]})

    def test_unknown_status_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.ready_wp_ids({"M3.WP1": "archived"}, {})  # type: ignore[dict-item]

    def test_malformed_ready_id_raises_value_error_when_sorted(self) -> None:
        with self.assertRaises(ValueError):
            engine.ready_wp_ids({"WP1": "todo"}, {})


if __name__ == "__main__":
    unittest.main()
