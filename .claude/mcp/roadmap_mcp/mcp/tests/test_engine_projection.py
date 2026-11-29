"""Unit tests for the L0-L3 projections in the roadmap engine (M3 WP8).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The field sets are written out from docs/roadmap-mcp-levels.md, not read from engine.py, so a wrong field set in the
engine fails here. The loader matches test_engine_core.py: store is registered under the name "store" before
engine.py is loaded, so both modules share one store copy.
"""

from __future__ import annotations

import copy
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

Milestone = store.Milestone
Wp = store.Wp
Caveat = store.Caveat

# docs/roadmap-mcp-levels.md, "Level definitions": the key set each row carries at each level.
L0_MILESTONE = {"id", "status"}
L1_MILESTONE = L0_MILESTONE | {"title", "mtype", "open_caveats"}
L2_MILESTONE = L1_MILESTONE | {"description", "depends_on", "open_caveat_rows", "wps"}
L3_MILESTONE = L2_MILESTONE | {"seq", "id_series", "next_wp_seq", "updated_revision", "dependents", "caveats"}

L0_WP = {"id", "status"}
L1_WP = L0_WP | {"title", "kind", "depth", "open_caveats"}
L2_WP = L1_WP | {"scope", "calls", "depends_on", "open_caveat_rows"}
L3_WP = L2_WP | {"milestone_id", "seq", "updated_revision", "dependents", "caveats"}

OPEN_CAVEAT_ROW = {"id", "kind", "text", "state"}
L3_CAVEAT_ROW = OPEN_CAVEAT_ROW | {"created_revision", "resolved_revision"}


def _state() -> dict:
    """Return a small roadmap with every projection feature present, in deliberately unsorted input order.

    M1 (seq 1, in-progress) has WP1 (done) and WP2 (todo, depends on WP1), plus a resolved note.
    M2 (seq 2, planned) has WP1 (todo, depends on M1.WP2), and M1000 (seq 1000, planned, long series) has WP1
    (todo, depends on M1.WP1 and M2.WP1). M1000 depends on M1 and M2; M2 depends on M1.
    Caveat 1 is an open blocker on M1.WP2, caveat 3 an open risk on M1.WP1, caveat 2 a resolved note on M1.
    """
    milestones = [
        Milestone("M1000", 1000, "milestone_long", "Long fix", "build", "planned", "long scope", 2, 9),
        Milestone("M2", 2, "milestone_short", "Second", "audit", "planned", "second scope", 2, 8),
        Milestone("M1", 1, "milestone_short", "First", "build", "in-progress", "first scope", 3, 7),
    ]
    wps = [
        Wp("M1000.WP1", "M1000", 1, "Long WP", "build", "full", "long wp scope", None, "todo", 9),
        Wp("M2.WP1", "M2", 1, "Second WP", "review", "surface", "review scope", 1, "todo", 8),
        Wp("M1.WP2", "M1", 2, "Second first WP", "build", "full", "wp two scope", 3, "todo", 7),
        Wp("M1.WP1", "M1", 1, "First WP", "build", "full", "wp one scope", 2, "done", 5),
    ]
    caveats = [
        Caveat(3, None, "M1.WP1", "risk", "watch the schema", "open", 5, None),
        Caveat(2, "M1", None, "note", "settled", "resolved", 3, 6),
        Caveat(1, None, "M1.WP2", "blocker", "needs a decision", "open", 4, None),
    ]
    milestone_depends_on = {"M2": ["M1"], "M1000": ["M2", "M1"]}
    wp_depends_on = {"M1.WP2": ["M1.WP1"], "M2.WP1": ["M1.WP2"], "M1000.WP1": ["M2.WP1", "M1.WP1"]}
    return {
        "revision": 42,
        "milestones": milestones,
        "wps": wps,
        "caveats": caveats,
        "milestone_depends_on": milestone_depends_on,
        "wp_depends_on": wp_depends_on,
    }


def _build(level: str, **overrides: object) -> dict:
    kwargs = _state()
    kwargs.update(overrides)
    return engine.build_projection(level, **kwargs)  # type: ignore[arg-type]


def _milestone_by_id(projection: dict, milestone_id: str) -> dict:
    return next(row for row in projection["milestones"] if row["id"] == milestone_id)


def _wp_by_id(milestone_row: dict, wp_id: str) -> dict:
    return next(row for row in milestone_row["wps"] if row["id"] == wp_id)


class ProjectionFieldSetTests(unittest.TestCase):
    def test_l0_rows_carry_only_id_and_status(self) -> None:
        out = _build("L0")
        self.assertEqual(set(out), {"level", "revision", "milestones", "wps"})
        for row in out["milestones"]:
            self.assertEqual(set(row), L0_MILESTONE)
        for row in out["wps"]:
            self.assertEqual(set(row), L0_WP)

    def test_l1_adds_title_type_depth_and_open_counts(self) -> None:
        out = _build("L1")
        self.assertEqual(set(out), {"level", "revision", "milestones", "wps"})
        for row in out["milestones"]:
            self.assertEqual(set(row), L1_MILESTONE)
        for row in out["wps"]:
            self.assertEqual(set(row), L1_WP)
        self.assertEqual(_milestone_by_id(out, "M1")["open_caveats"], 0)
        wp_two = next(row for row in out["wps"] if row["id"] == "M1.WP2")
        self.assertEqual(wp_two["open_caveats"], 1)
        self.assertEqual(wp_two["kind"], "build")
        self.assertEqual(wp_two["depth"], "full")

    def test_l2_adds_scope_dependencies_and_open_caveat_rows(self) -> None:
        out = _build("L2")
        self.assertEqual(set(out), {"level", "revision", "milestones"})
        for milestone_row in out["milestones"]:
            self.assertEqual(set(milestone_row), L2_MILESTONE)
            for wp_row in milestone_row["wps"]:
                self.assertEqual(set(wp_row), L2_WP)
                for caveat_row in wp_row["open_caveat_rows"]:
                    self.assertEqual(set(caveat_row), OPEN_CAVEAT_ROW)
        m1 = _milestone_by_id(out, "M1")
        self.assertEqual(m1["description"], "first scope")
        self.assertEqual(m1["depends_on"], [])
        self.assertEqual(_milestone_by_id(out, "M2")["depends_on"], ["M1"])

    def test_l3_adds_seq_revisions_dependents_and_all_caveats(self) -> None:
        out = _build("L3")
        for milestone_row in out["milestones"]:
            self.assertEqual(set(milestone_row), L3_MILESTONE)
            for caveat_row in milestone_row["caveats"]:
                self.assertEqual(set(caveat_row), L3_CAVEAT_ROW)
            for wp_row in milestone_row["wps"]:
                self.assertEqual(set(wp_row), L3_WP)
                for caveat_row in wp_row["caveats"]:
                    self.assertEqual(set(caveat_row), L3_CAVEAT_ROW)
        m1 = _milestone_by_id(out, "M1")
        self.assertEqual(m1["seq"], 1)
        self.assertEqual(m1["id_series"], "milestone_short")
        self.assertEqual(m1["next_wp_seq"], 3)
        self.assertEqual(m1["updated_revision"], 7)
        self.assertEqual(m1["dependents"], ["M2", "M1000"])
        wp_two = _wp_by_id(m1, "M1.WP2")
        self.assertEqual(wp_two["dependents"], ["M2.WP1"])
        self.assertEqual(wp_two["milestone_id"], "M1")
        self.assertEqual(wp_two["seq"], 2)

    def test_each_level_keeps_the_fields_of_the_level_below(self) -> None:
        # A level adds fields and never removes or renames one, so each row is a superset of the level below.
        levels = ("L0", "L1", "L2", "L3")
        for lower, upper in zip(levels, levels[1:]):
            lower_out, upper_out = _build(lower), _build(upper)
            for lower_row, upper_row in zip(lower_out["milestones"], upper_out["milestones"]):
                with self.subTest(level=upper, milestone=lower_row["id"]):
                    self.assertTrue(set(lower_row) <= set(upper_row))


class ProjectionShapeTests(unittest.TestCase):
    def test_l0_and_l1_are_flat_lists(self) -> None:
        for level in ("L0", "L1"):
            with self.subTest(level=level):
                out = _build(level)
                self.assertEqual([row["id"] for row in out["wps"]], ["M1.WP1", "M1.WP2", "M2.WP1", "M1000.WP1"])
                for milestone_row in out["milestones"]:
                    self.assertNotIn("wps", milestone_row)

    def test_l2_and_l3_nest_wps_under_their_milestone(self) -> None:
        for level in ("L2", "L3"):
            with self.subTest(level=level):
                out = _build(level)
                self.assertNotIn("wps", out)
                m1 = _milestone_by_id(out, "M1")
                self.assertEqual([row["id"] for row in m1["wps"]], ["M1.WP1", "M1.WP2"])
                all_nested = [row["id"] for m in out["milestones"] for row in m["wps"]]
                self.assertEqual(sorted(all_nested), ["M1.WP1", "M1.WP2", "M1000.WP1", "M2.WP1"])

    def test_ordering_is_by_milestone_seq_then_wp_seq(self) -> None:
        out = _build("L0")
        self.assertEqual([row["id"] for row in out["milestones"]], ["M1", "M2", "M1000"])
        self.assertEqual([row["id"] for row in out["wps"]], ["M1.WP1", "M1.WP2", "M2.WP1", "M1000.WP1"])

    def test_dependency_lists_are_sorted_by_target_seq(self) -> None:
        out = _build("L2")
        long_milestone = _milestone_by_id(out, "M1000")
        self.assertEqual(long_milestone["depends_on"], ["M1", "M2"])
        long_wp = _wp_by_id(long_milestone, "M1000.WP1")
        self.assertEqual(long_wp["depends_on"], ["M1.WP1", "M2.WP1"])

    def test_ready_is_present_only_when_requested_and_sorted(self) -> None:
        self.assertNotIn("ready", _build("L1"))
        with_ready = _build("L2", include_ready=True)
        self.assertEqual(with_ready["ready"], ["M1.WP2"])


class ProjectionCaveatTests(unittest.TestCase):
    def test_open_caveat_rows_hold_only_open_caveats(self) -> None:
        out = _build("L2")
        wp_two = _wp_by_id(_milestone_by_id(out, "M1"), "M1.WP2")
        self.assertEqual(
            wp_two["open_caveat_rows"],
            [{"id": 1, "kind": "blocker", "text": "needs a decision", "state": "open"}],
        )
        m1 = _milestone_by_id(out, "M1")
        self.assertEqual(m1["open_caveat_rows"], [])

    def test_l3_open_caveat_has_null_resolved_revision(self) -> None:
        out = _build("L3")
        wp_two = _wp_by_id(_milestone_by_id(out, "M1"), "M1.WP2")
        self.assertEqual(len(wp_two["caveats"]), 1)
        open_row = wp_two["caveats"][0]
        self.assertEqual(open_row["state"], "open")
        self.assertIsNone(open_row["resolved_revision"])
        self.assertEqual(open_row["created_revision"], 4)

    def test_l3_resolved_caveat_keeps_its_resolved_revision(self) -> None:
        out = _build("L3")
        m1 = _milestone_by_id(out, "M1")
        self.assertEqual(
            m1["caveats"],
            [
                {
                    "id": 2,
                    "kind": "note",
                    "text": "settled",
                    "state": "resolved",
                    "created_revision": 3,
                    "resolved_revision": 6,
                }
            ],
        )

    def test_open_counts_exclude_resolved_caveats(self) -> None:
        out = _build("L1")
        self.assertEqual(_milestone_by_id(out, "M1")["open_caveats"], 0)
        wp_one = next(row for row in out["wps"] if row["id"] == "M1.WP1")
        self.assertEqual(wp_one["open_caveats"], 1)

    def test_caveat_with_no_owner_is_rejected(self) -> None:
        bad = Caveat(9, None, None, "note", "orphan", "open", 1, None)
        with self.assertRaises(ValueError):
            _build("L3", caveats=[bad])

    def test_caveat_with_two_owners_is_rejected(self) -> None:
        bad = Caveat(9, "M1", "M1.WP1", "note", "double", "open", 1, None)
        with self.assertRaises(ValueError):
            _build("L3", caveats=[bad])


class ProjectionPurityTests(unittest.TestCase):
    def test_building_every_level_leaves_inputs_unchanged(self) -> None:
        state = _state()
        snapshot = copy.deepcopy(state)
        for level in ("L0", "L1", "L2", "L3"):
            with self.subTest(level=level):
                engine.build_projection(
                    level,  # type: ignore[arg-type]
                    revision=state["revision"],
                    milestones=state["milestones"],
                    wps=state["wps"],
                    caveats=state["caveats"],
                    milestone_depends_on=state["milestone_depends_on"],
                    wp_depends_on=state["wp_depends_on"],
                    include_ready=True,
                )
                self.assertEqual(state, snapshot)

    def test_revision_is_echoed_not_changed(self) -> None:
        for level in ("L0", "L1", "L2", "L3"):
            with self.subTest(level=level):
                self.assertEqual(_build(level)["revision"], 42)
                self.assertEqual(_build(level, revision=7)["revision"], 7)

    def test_same_input_gives_same_projection(self) -> None:
        self.assertEqual(_build("L3", include_ready=True), _build("L3", include_ready=True))


class ProjectionErrorTests(unittest.TestCase):
    def test_unknown_level_raises_value_error(self) -> None:
        for level in ("L4", "l1", ""):
            with self.subTest(level=level):
                with self.assertRaises(ValueError):
                    engine.build_projection(
                        level,  # type: ignore[arg-type]
                        revision=1,
                        milestones=[],
                        wps=[],
                        caveats=[],
                        milestone_depends_on={},
                        wp_depends_on={},
                    )

    def test_duplicate_milestone_id_raises_value_error(self) -> None:
        state = _state()
        duplicate = state["milestones"] + [state["milestones"][0]]
        with self.assertRaises(ValueError):
            _build("L0", milestones=duplicate)

    def test_duplicate_wp_id_raises_value_error(self) -> None:
        state = _state()
        duplicate = state["wps"] + [state["wps"][0]]
        with self.assertRaises(ValueError):
            _build("L0", wps=duplicate)

    def test_wp_naming_unknown_milestone_raises_value_error(self) -> None:
        orphan = Wp("M9.WP1", "M9", 1, "Orphan", "build", "full", "", None, "todo", 1)
        state = _state()
        with self.assertRaises(ValueError):
            _build("L0", wps=state["wps"] + [orphan])


if __name__ == "__main__":
    unittest.main()
