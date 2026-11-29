"""Unit tests for the roadmap engine core: ID series policy, status transitions, dependency DAG checks (M3 WP1, WP2).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The transition expectations are written out from docs/roadmap-mcp-errors-caveats.md section 2, not read from
engine.py, so a wrong table in the engine fails here. The engine imports store by the module name "store", so
this module registers its single store copy under that name before loading engine.py. Both modules then share
one StoreError class.
"""

from __future__ import annotations

import itertools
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

# docs/roadmap-mcp-errors-caveats.md section 2: the allowed targets for each current status.
WP_ALLOWED: dict[str, set[str]] = {
    "todo": {"done", "blocked", "dropped"},
    "blocked": {"todo", "dropped"},
    "done": {"todo"},
    "dropped": set(),
}
MILESTONE_ALLOWED: dict[str, set[str]] = {
    "planned": {"in-progress", "blocked", "dropped"},
    "in-progress": {"done", "blocked", "planned", "dropped"},
    "blocked": {"planned", "in-progress", "dropped"},
    "done": {"in-progress"},
    "dropped": set(),
}


class MilestoneSeriesTests(unittest.TestCase):
    def test_normal_next_one_uses_short_series(self) -> None:
        self.assertEqual(engine.milestone_series_for("normal", 1), "milestone_short")

    def test_normal_next_999_still_uses_short_series(self) -> None:
        self.assertEqual(engine.milestone_series_for("normal", 999), "milestone_short")

    def test_normal_next_1000_falls_back_to_long_series(self) -> None:
        self.assertEqual(engine.milestone_series_for("normal", 1000), "milestone_long")

    def test_fix_and_perf_always_use_long_series(self) -> None:
        for kind, next_value in itertools.product(("fix", "perf"), (1, 999, 1000)):
            with self.subTest(kind=kind, next_value=next_value):
                self.assertEqual(engine.milestone_series_for(kind, next_value), "milestone_long")

    def test_unknown_kind_is_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.milestone_series_for("hotfix", 1)  # type: ignore[arg-type]


class MilestoneIdTests(unittest.TestCase):
    def test_short_series_first_value_formats_m1(self) -> None:
        self.assertEqual(engine.milestone_id_for("milestone_short", 1), "M1")

    def test_long_series_first_value_formats_m1000(self) -> None:
        self.assertEqual(engine.milestone_id_for("milestone_long", 1000), "M1000")

    def test_value_outside_series_range_raises(self) -> None:
        with self.assertRaises(ValueError):
            engine.milestone_id_for("milestone_short", 1000)
        with self.assertRaises(ValueError):
            engine.milestone_id_for("milestone_short", 0)
        with self.assertRaises(ValueError):
            engine.milestone_id_for("milestone_long", 999)


class SeriesExhaustionTests(unittest.TestCase):
    def test_next_above_max_raises_id_series_exhausted(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_series_exhaustion("milestone_short", 1000, 999)
        error = ctx.exception
        self.assertEqual(error.code, "storage_error")
        self.assertFalse(error.retryable)
        self.assertEqual(
            error.details,
            {
                "series": "milestone_short",
                "reason": "id_series_exhausted",
                "max_value": 999,
                "sqlite_code": None,
            },
        )

    def test_next_equal_to_max_is_still_allowed(self) -> None:
        self.assertIsNone(engine.check_series_exhaustion("milestone_short", 999, 999))

    def test_unbounded_series_is_never_exhausted(self) -> None:
        self.assertIsNone(engine.check_series_exhaustion("milestone_long", 10**9, None))


class WpTransitionTests(unittest.TestCase):
    def test_every_pair_matches_section_2_table(self) -> None:
        statuses = tuple(WP_ALLOWED)
        for current, requested in itertools.product(statuses, statuses):
            with self.subTest(current=current, requested=requested):
                if requested in WP_ALLOWED[current]:
                    self.assertIsNone(engine.check_wp_transition(current, requested, id_="M3.WP6"))
                else:
                    with self.assertRaises(engine.StoreError) as ctx:
                        engine.check_wp_transition(current, requested, id_="M3.WP6")
                    error = ctx.exception
                    self.assertEqual(error.code, "illegal_transition")
                    self.assertFalse(error.retryable)
                    self.assertEqual(
                        error.details,
                        {"entity": "wp", "id": "M3.WP6", "from": current, "to": requested},
                    )

    def test_unknown_status_is_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.check_wp_transition("todo", "archived", id_="M3.WP6")  # type: ignore[arg-type]


class MilestoneTransitionTests(unittest.TestCase):
    def test_every_pair_matches_section_2_table(self) -> None:
        statuses = tuple(MILESTONE_ALLOWED)
        for current, requested in itertools.product(statuses, statuses):
            with self.subTest(current=current, requested=requested):
                if requested in MILESTONE_ALLOWED[current]:
                    self.assertIsNone(engine.check_milestone_transition(current, requested, id_="M3"))
                else:
                    with self.assertRaises(engine.StoreError) as ctx:
                        engine.check_milestone_transition(current, requested, id_="M3")
                    error = ctx.exception
                    self.assertEqual(error.code, "illegal_transition")
                    self.assertFalse(error.retryable)
                    self.assertEqual(
                        error.details,
                        {"entity": "milestone", "id": "M3", "from": current, "to": requested},
                    )

    def test_unknown_status_is_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            engine.check_milestone_transition("archived", "done", id_="M3")  # type: ignore[arg-type]


class CycleCheckTests(unittest.TestCase):
    def test_self_edge_is_cycle_of_length_one(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle({}, ("A", "A"), edge_kind="wp")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": ["A", "A"]})

    def test_two_node_cycle_reports_path_in_dependency_direction(self) -> None:
        # A depends on B already; adding B -> A closes the loop.
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle({"A": ["B"]}, ("B", "A"), edge_kind="milestone")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(ctx.exception.details, {"edge": "milestone", "cycle": ["B", "A", "B"]})

    def test_chain_edges_do_not_form_cycle(self) -> None:
        edges = {"A": ["B"], "B": ["C"]}
        self.assertIsNone(engine.check_no_cycle(edges, ("A", "C"), edge_kind="wp"))
        self.assertIsNone(engine.check_no_cycle(edges, ("D", "A"), edge_kind="wp"))


class EdgeEndpointTests(unittest.TestCase):
    KNOWN = frozenset({"A", "B"})

    def test_unknown_source_reports_role_target(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_edge_endpoints(("X", "A"), entity="wp", known_ids=self.KNOWN)
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details, {"entity": "wp", "id": "X", "role": "target"})

    def test_unknown_target_reports_role_dependency(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_edge_endpoints(("A", "X"), entity="milestone", known_ids=self.KNOWN)
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details, {"entity": "milestone", "id": "X", "role": "dependency"})

    def test_both_unknown_reports_source_first(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_edge_endpoints(("X", "Y"), entity="wp", known_ids=self.KNOWN)
        self.assertEqual(ctx.exception.details, {"entity": "wp", "id": "X", "role": "target"})

    def test_known_endpoints_pass(self) -> None:
        self.assertIsNone(engine.check_edge_endpoints(("A", "B"), entity="wp", known_ids=self.KNOWN))


class TopologicalOrderTests(unittest.TestCase):
    def test_chain_lists_dependencies_first(self) -> None:
        # C depends on B, B depends on A.
        self.assertEqual(engine.topological_order({"C": ["B"], "B": ["A"]}, edge_kind="wp"), ["A", "B", "C"])

    def test_two_node_cycle_raises_dependency_cycle(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.topological_order({"A": ["B"], "B": ["A"]}, edge_kind="wp")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": ["A", "B", "A"]})

    def test_self_loop_raises_dependency_cycle(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.topological_order({"A": ["A"]}, edge_kind="milestone")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(ctx.exception.details, {"edge": "milestone", "cycle": ["A", "A"]})

    def test_long_chain_does_not_hit_recursion_limit(self) -> None:
        length = 5000
        edges = {f"N{i}": [f"N{i + 1}"] for i in range(length)}
        order = engine.topological_order(edges, edge_kind="wp")
        self.assertEqual(order, [f"N{i}" for i in range(length, -1, -1)])


if __name__ == "__main__":
    unittest.main()
