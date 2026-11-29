"""Edge-case tests for the dependency DAG checks, the ready solver, and projection determinism (M6 WP2).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Every expected value is written out in this file from its fixture, never read from the live ROADMAP.md, so the suite
does not change when the roadmap does. The loader matches the other engine test modules: store is registered under
the name "store" before engine.py is loaded, so both modules share one store copy.

Determinism is checked two ways: repeated calls must serialise identically (json.dumps keeps key order), and
permuting the input lists or the insertion order of the dependency mappings must not change the result.
"""

from __future__ import annotations

import itertools
import json
import random
import sys
import unittest
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent

if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# engine.py does "from store import ...", so importing engine loads the one store module named "store".
# Tests import that same module object; loading store under a second name would create a second StoreError.
import engine  # noqa: E402
import store  # noqa: E402

Milestone = store.Milestone
Wp = store.Wp
Caveat = store.Caveat

LEVELS = ("L0", "L1", "L2", "L3")
LONG_LENGTH = 2000  # long enough to exceed any recursive DFS depth, short enough to keep the suite fast


def _ring(length: int) -> dict[str, list[str]]:
    """N0 -> N1 -> ... -> N(length-1) -> N0, where each node depends on the next."""
    return {f"N{i}": [f"N{(i + 1) % length}"] for i in range(length)}


def _chain(length: int) -> dict[str, list[str]]:
    """N0 -> N1 -> ... -> N(length-1), acyclic; the last node has no entry."""
    return {f"N{i}": [f"N{i + 1}"] for i in range(length - 1)}


def _order_violations(order: list[str], edges: Mapping[str, Iterable[str]]) -> list[str]:
    """Return the ways order breaks the dependencies-first rule for edges. An empty list means the order is valid."""
    problems: list[str] = []
    position = {node: index for index, node in enumerate(order)}
    if len(position) != len(order):
        problems.append("order repeats a node")
    nodes = set(edges) | {target for targets in edges.values() for target in targets}
    if set(position) != nodes:
        problems.append("order does not list exactly the graph nodes")
    for source, targets in edges.items():
        for target in targets:
            if source in position and target in position and position[target] > position[source]:
                problems.append(f"{source} is placed before its dependency {target}")
    return problems


def _cycle_violations(cycle: list[str], edges: Mapping[str, Iterable[str]]) -> list[str]:
    """Return the ways cycle fails to be a closed walk along dependency edges. An empty list means it is valid."""
    problems: list[str] = []
    if len(cycle) < 2 or cycle[0] != cycle[-1]:
        problems.append("cycle does not start and end at the same node")
    for source, target in zip(cycle, cycle[1:]):
        if target not in edges.get(source, ()):
            problems.append(f"{source} -> {target} is not an edge")
    return problems


def _ready_fixture() -> tuple[dict[str, str], dict[str, list[str]]]:
    # Ready: M1.WP2, M1.WP10 (depends on done M1.WP1), M2.WP1 (depends on done M1.WP1), M10.WP2 (no dependencies).
    # Not ready: M10.WP1 (waits on todo M2.WP1 and M1.WP10), M2.WP2 (blocked), M1.WP1 (done).
    statuses = {
        "M10.WP1": "todo",
        "M10.WP2": "todo",
        "M2.WP1": "todo",
        "M2.WP2": "blocked",
        "M1.WP2": "todo",
        "M1.WP10": "todo",
        "M1.WP1": "done",
    }
    depends_on = {
        "M10.WP1": ["M2.WP1", "M1.WP10"],
        "M2.WP1": ["M1.WP1"],
        "M1.WP2": ["M1.WP1"],
        "M1.WP10": ["M1.WP1"],
    }
    return statuses, depends_on


READY_EXPECTED = ["M1.WP2", "M1.WP10", "M2.WP1", "M10.WP2"]  # numeric milestone then WP order, not string order


def _projection_state() -> dict[str, Any]:
    """A roadmap whose input lists and mappings are permuted by the determinism tests.

    Milestones M1 (seq 1), M2 (seq 2), M10 (seq 10): string order and numeric order disagree on M10.
    M1.WP10 exists so WP ordering is also checked numerically. Ready at include_ready: M1.WP2 and M1.WP10.
    """
    milestones = [
        Milestone("M10", 10, "milestone_short", "Tenth", "build", "planned", "tenth scope", 2, 30),
        Milestone("M2", 2, "milestone_short", "Second", "audit", "in-progress", "second scope", 3, 20),
        Milestone("M1", 1, "milestone_short", "First", "build", "in-progress", "first scope", 3, 10),
    ]
    wps = [
        Wp("M1.WP1", "M1", 1, "One", "build", "full", "scope one", None, "done", 11),
        Wp("M1.WP2", "M1", 2, "Two", "build", "full", "scope two", 3, "todo", 12),
        Wp("M1.WP10", "M1", 10, "Ten", "review", "surface", "scope ten", None, "todo", 13),
        Wp("M2.WP1", "M2", 1, "Second WP", "review", "surface", "scope second", 1, "todo", 21),
        Wp("M10.WP1", "M10", 1, "Tenth WP", "build", "full", "scope tenth", None, "blocked", 31),
    ]
    caveats = [
        Caveat(1, None, "M1.WP2", "blocker", "needs a decision", "open", 14, None),
        Caveat(2, "M2", None, "risk", "watch the schema", "open", 22, None),
        Caveat(3, "M1", None, "note", "settled", "resolved", 15, 16),
    ]
    return {
        "revision": 40,
        "milestones": milestones,
        "wps": wps,
        "caveats": caveats,
        "milestone_depends_on": {"M2": ["M1"], "M10": ["M2", "M1"]},
        "wp_depends_on": {
            "M1.WP2": ["M1.WP1"],
            "M1.WP10": ["M1.WP1"],
            "M2.WP1": ["M1.WP2"],
            "M10.WP1": ["M2.WP1", "M1.WP10"],
        },
    }


def _projection(level: str, **overrides: Any) -> dict[str, Any]:
    kwargs = _projection_state()
    kwargs.update(overrides)
    return engine.build_projection(level, **kwargs)  # type: ignore[arg-type]


class DagCycleEdgeCaseTests(unittest.TestCase):
    def test_existing_self_loop_does_not_block_an_unrelated_edge(self) -> None:
        self.assertIsNone(engine.check_no_cycle({"A": ["A"]}, ("B", "A"), edge_kind="wp"))

    def test_self_edge_inside_a_larger_graph_is_a_cycle_of_length_one(self) -> None:
        edges = {"B": ["A"], "C": ["B"]}
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle(edges, ("C", "C"), edge_kind="wp")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": ["C", "C"]})

    def test_long_ring_is_reported_in_full_by_topological_order(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.topological_order(_ring(LONG_LENGTH), edge_kind="wp")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        expected = [f"N{i}" for i in range(LONG_LENGTH)] + ["N0"]
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": expected})

    def test_new_edge_closing_a_long_chain_reports_the_full_loop(self) -> None:
        last = f"N{LONG_LENGTH - 1}"
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle(_chain(LONG_LENGTH), (last, "N0"), edge_kind="wp")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        expected = [last] + [f"N{i}" for i in range(LONG_LENGTH)]
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": expected})

    def test_shortcut_along_a_long_chain_is_not_a_cycle(self) -> None:
        self.assertIsNone(engine.check_no_cycle(_chain(LONG_LENGTH), ("N0", f"N{LONG_LENGTH - 1}"), edge_kind="wp"))

    def test_diamond_orders_the_shared_dependency_first(self) -> None:
        # D depends on B and C; both depend on A.
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"]}
        order = engine.topological_order(edges, edge_kind="wp")
        self.assertEqual(_order_violations(order, edges), [])
        self.assertEqual(order, ["A", "B", "C", "D"])

    def test_redundant_diamond_edge_is_not_a_cycle(self) -> None:
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"]}
        self.assertIsNone(engine.check_no_cycle(edges, ("D", "A"), edge_kind="wp"))

    def test_diamond_back_edge_reports_the_shortest_loop(self) -> None:
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"]}
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle(edges, ("A", "D"), edge_kind="wp")
        self.assertEqual(ctx.exception.details, {"edge": "wp", "cycle": ["A", "D", "B", "A"]})

    def test_cross_milestone_loop_is_reported_with_full_path(self) -> None:
        # M2.WP1 depends on M1.WP2, which depends on M1.WP1. Making M1.WP1 depend on M2.WP1 closes the loop.
        edges = {"M1.WP2": ["M1.WP1"], "M2.WP1": ["M1.WP2"]}
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle(edges, ("M1.WP1", "M2.WP1"), edge_kind="wp")
        self.assertEqual(
            ctx.exception.details,
            {"edge": "wp", "cycle": ["M1.WP1", "M2.WP1", "M1.WP2", "M1.WP1"]},
        )

    def test_cross_milestone_edge_without_loop_passes(self) -> None:
        edges = {"M2.WP1": ["M1.WP2"]}
        self.assertIsNone(engine.check_no_cycle(edges, ("M1.WP1", "M2.WP1"), edge_kind="wp"))

    def test_milestone_loop_is_reported_with_milestone_edge_kind(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_no_cycle({"M1": ["M2"]}, ("M2", "M1"), edge_kind="milestone")
        self.assertEqual(ctx.exception.details, {"edge": "milestone", "cycle": ["M2", "M1", "M2"]})

    def test_dangling_source_is_reported_with_role_target(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_edge_endpoints(("M1.WP9", "M1.WP1"), entity="wp", known_ids={"M1.WP1"})
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details, {"entity": "wp", "id": "M1.WP9", "role": "target"})

    def test_dangling_target_is_reported_with_role_dependency(self) -> None:
        with self.assertRaises(engine.StoreError) as ctx:
            engine.check_edge_endpoints(("M1.WP1", "M1.WP9"), entity="wp", known_ids={"M1.WP1"})
        self.assertEqual(ctx.exception.code, "unknown_id")
        self.assertEqual(ctx.exception.details, {"entity": "wp", "id": "M1.WP9", "role": "dependency"})

    def test_target_without_its_own_entry_is_a_node_in_the_order(self) -> None:
        # topological_order documents that every reachable target is a node, so a dangling target is placed too.
        self.assertEqual(engine.topological_order({"A": ["GHOST"]}, edge_kind="wp"), ["GHOST", "A"])

    def test_projection_rejects_a_wp_dependency_on_an_unknown_wp(self) -> None:
        with self.assertRaises(ValueError):
            _projection("L2", wp_depends_on={"M1.WP2": ["M1.WP9"]})

    def test_projection_rejects_a_dependency_from_an_unknown_wp(self) -> None:
        with self.assertRaises(ValueError):
            _projection("L2", wp_depends_on={"M9.WP1": ["M1.WP1"]})

    def test_projection_rejects_a_milestone_dependency_on_an_unknown_milestone(self) -> None:
        with self.assertRaises(ValueError):
            _projection("L2", milestone_depends_on={"M2": ["M9"]})


class ReadySolverEdgeCaseTests(unittest.TestCase):
    def test_self_dependency_is_never_ready(self) -> None:
        ready = engine.ready_wp_ids({"M1.WP1": "todo", "M1.WP2": "todo"}, {"M1.WP1": ["M1.WP1"]})
        self.assertEqual(ready, ["M1.WP2"])

    def test_wps_in_a_loop_are_never_ready(self) -> None:
        statuses = {"M1.WP1": "todo", "M1.WP2": "todo", "M1.WP3": "todo"}
        depends_on = {"M1.WP1": ["M1.WP2"], "M1.WP2": ["M1.WP1"], "M1.WP3": []}
        self.assertEqual(engine.ready_wp_ids(statuses, depends_on), ["M1.WP3"])

    def test_ready_fixture_matches_expected_numeric_order(self) -> None:
        statuses, depends_on = _ready_fixture()
        self.assertEqual(engine.ready_wp_ids(statuses, depends_on), READY_EXPECTED)


class DeterminismTests(unittest.TestCase):
    def test_ready_solver_repeated_calls_are_identical(self) -> None:
        statuses, depends_on = _ready_fixture()
        for _ in range(5):
            self.assertEqual(engine.ready_wp_ids(statuses, depends_on), READY_EXPECTED)

    def test_ready_solver_is_identical_for_every_insertion_order(self) -> None:
        statuses, depends_on = _ready_fixture()
        status_items = list(statuses.items())
        dependency_items = list(depends_on.items())
        for status_perm in itertools.permutations(status_items):
            for dependency_perm in itertools.permutations(dependency_items):
                with self.subTest(statuses=status_perm, depends_on=dependency_perm):
                    self.assertEqual(
                        engine.ready_wp_ids(dict(status_perm), dict(dependency_perm)),
                        READY_EXPECTED,
                    )

    def test_ready_solver_ignores_dependency_list_order(self) -> None:
        statuses, depends_on = _ready_fixture()
        reversed_lists = {wp: list(reversed(deps)) for wp, deps in depends_on.items()}
        self.assertEqual(engine.ready_wp_ids(statuses, reversed_lists), READY_EXPECTED)

    def test_topological_order_repeated_calls_are_identical(self) -> None:
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"], "E": ["D", "A"]}
        first = engine.topological_order(edges, edge_kind="wp")
        for _ in range(5):
            self.assertEqual(engine.topological_order(edges, edge_kind="wp"), first)

    def test_topological_order_is_valid_for_every_insertion_order(self) -> None:
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"], "E": ["D", "A"]}
        for perm in itertools.permutations(edges.items()):
            with self.subTest(insertion=[key for key, _ in perm]):
                shuffled = dict(perm)
                order = engine.topological_order(shuffled, edge_kind="wp")
                self.assertEqual(_order_violations(order, shuffled), [])

    def test_cycle_report_is_a_valid_loop_for_every_insertion_order(self) -> None:
        # The loop chosen may depend on neighbour order, but it must be a closed walk of the shortest length: 4.
        edges = {"D": ["B", "C"], "B": ["A"], "C": ["A"]}
        for perm in itertools.permutations(edges.items()):
            with self.subTest(insertion=[key for key, _ in perm]):
                shuffled = dict(perm)
                with self.assertRaises(engine.StoreError) as ctx:
                    engine.check_no_cycle(shuffled, ("A", "D"), edge_kind="wp")
                cycle = ctx.exception.details["cycle"]
                # The cycle closes through the proposed edge A -> D, which is not yet in the graph, so validate
                # against the graph as it would be after the insertion.
                with_candidate = {**shuffled, "A": [*shuffled.get("A", []), "D"]}
                self.assertEqual(_cycle_violations(cycle, with_candidate), [])
                self.assertEqual(len(cycle), 4)

    def test_projection_repeated_builds_serialise_identically(self) -> None:
        for level in LEVELS:
            for include_ready in (False, True):
                with self.subTest(level=level, include_ready=include_ready):
                    first = json.dumps(_projection(level, include_ready=include_ready))
                    for _ in range(3):
                        self.assertEqual(json.dumps(_projection(level, include_ready=include_ready)), first)

    def test_projection_ready_list_is_stable_and_sorted(self) -> None:
        self.assertEqual(_projection("L0", include_ready=True)["ready"], ["M1.WP2", "M1.WP10"])

    def test_projection_ignores_milestone_list_order(self) -> None:
        state = _projection_state()
        for level in LEVELS:
            baseline = json.dumps(_projection(level, include_ready=True))
            for perm in itertools.permutations(state["milestones"]):
                with self.subTest(level=level, order=[m.id for m in perm]):
                    self.assertEqual(json.dumps(_projection(level, include_ready=True, milestones=list(perm))), baseline)

    def test_projection_ignores_wp_list_order(self) -> None:
        state = _projection_state()
        for level in LEVELS:
            baseline = json.dumps(_projection(level, include_ready=True))
            for perm in itertools.permutations(state["wps"]):
                with self.subTest(level=level, order=[w.id for w in perm]):
                    self.assertEqual(json.dumps(_projection(level, include_ready=True, wps=list(perm))), baseline)

    def test_projection_ignores_caveat_list_order(self) -> None:
        state = _projection_state()
        for level in LEVELS:
            baseline = json.dumps(_projection(level, include_ready=True))
            for perm in itertools.permutations(state["caveats"]):
                with self.subTest(level=level, order=[c.id for c in perm]):
                    self.assertEqual(json.dumps(_projection(level, include_ready=True, caveats=list(perm))), baseline)

    def test_projection_ignores_dependency_mapping_insertion_order(self) -> None:
        state = _projection_state()
        for level in LEVELS:
            baseline = json.dumps(_projection(level, include_ready=True))
            for wp_perm in itertools.permutations(state["wp_depends_on"].items()):
                for ms_perm in itertools.permutations(state["milestone_depends_on"].items()):
                    with self.subTest(level=level):
                        self.assertEqual(
                            json.dumps(
                                _projection(
                                    level,
                                    include_ready=True,
                                    wp_depends_on=dict(wp_perm),
                                    milestone_depends_on=dict(ms_perm),
                                )
                            ),
                            baseline,
                        )

    def test_projection_is_identical_under_combined_seeded_shuffles(self) -> None:
        # Fixed seed: the shuffles differ from one run to the next only if the engine is nondeterministic.
        rng = random.Random(6002)
        state = _projection_state()
        for level in LEVELS:
            baseline = json.dumps(_projection(level, include_ready=True))
            for _ in range(25):
                milestones = list(state["milestones"])
                wps = list(state["wps"])
                caveats = list(state["caveats"])
                wp_items = list(state["wp_depends_on"].items())
                ms_items = list(state["milestone_depends_on"].items())
                for seq in (milestones, wps, caveats, wp_items, ms_items):
                    rng.shuffle(seq)
                with self.subTest(level=level):
                    shuffled = _projection(
                        level,
                        include_ready=True,
                        milestones=milestones,
                        wps=wps,
                        caveats=caveats,
                        wp_depends_on=dict(wp_items),
                        milestone_depends_on=dict(ms_items),
                    )
                    self.assertEqual(json.dumps(shuffled), baseline)


if __name__ == "__main__":
    unittest.main()
