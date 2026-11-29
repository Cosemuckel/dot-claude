"""Atomicity and check-order tests for the roadmap write handlers (M4 WP8 rework).

Each write tool call runs as one BEGIN IMMEDIATE transaction: a failure after some rows were written leaves no
partial state and does not move the revision (D1). A successful call bumps the revision once. Field validation
precedes lookups, and unknown IDs precede cycle checks (D4). Failures are injected by patching the in-transaction
primitive that a handler calls after earlier writes, so the rollback runs against a real database file.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from test_server_handlers import HandlerTestCase  # noqa: E402

import server  # noqa: E402
from store import StoreError  # noqa: E402


def _injected_failure(primitive: str) -> Any:
    return mock.patch.object(
        server,
        primitive,
        side_effect=StoreError("storage_error", "injected failure", retryable=False, details={"sqlite_code": None}),
    )


class PlanAtomicityTests(HandlerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.milestone_id = self.add_milestone("Foundations")
        self.other_id = self.add_milestone("Second")

    def milestone_depends_on(self, milestone_id: str) -> list[str]:
        milestones = {m["id"]: m for m in self.poll({"level": "L2"})["milestones"]}
        return milestones[milestone_id]["depends_on"]

    def test_failed_plan_leaves_no_partial_state(self) -> None:
        existing = self.add_wp(self.milestone_id, "Existing")
        before_revision = self.revision()
        before_rows = self.wp_rows()
        arguments = {
            "id": self.milestone_id,
            "depends_on": [self.other_id],
            "wps": [
                {"title": "A", "wp_kind": "build", "depth": "surface"},
                {"title": "B", "wp_kind": "build", "depth": "surface", "depends_on": [existing]},
            ],
            "wp_updates": [{"id": existing, "scope": "changed"}],
        }
        # The milestone edge and both new WPs are written before the WP edge fails (or the scope update, below).
        for primitive in ("add_wp_dependency_in_tx", "update_wp_in_tx"):
            with self.subTest(primitive=primitive), _injected_failure(primitive):
                error = self.failure("roadmap_plan", arguments)
                self.assertEqual(error["code"], "storage_error")
                self.assertEqual(self.revision(), before_revision)
                self.assertEqual(self.wp_rows(), before_rows)
                self.assertEqual(self.milestone_depends_on(self.milestone_id), [])

    def test_successful_plan_advances_revision_once(self) -> None:
        before_revision = self.revision()
        self.payload(
            "roadmap_plan",
            {
                "id": self.milestone_id,
                "depends_on": [self.other_id],
                "wps": [
                    {"title": "A", "wp_kind": "build", "depth": "surface"},
                    {
                        "title": "B",
                        "wp_kind": "build",
                        "depth": "surface",
                        "depends_on": [f"{self.milestone_id}.WP1"],
                    },
                ],
            },
        )
        self.assertEqual(self.revision(), before_revision + 1)


class AddAtomicityTests(HandlerTestCase):
    def test_failed_wp_add_creates_no_wp_and_keeps_the_sequence(self) -> None:
        milestone_id = self.add_milestone("Foundations")
        first = self.add_wp(milestone_id, "First")
        before_revision = self.revision()
        before_rows = self.wp_rows()
        with _injected_failure("add_wp_dependency_in_tx"):
            error = self.failure("roadmap_add", {
                "entity": "wp", "title": "Second", "milestone_id": milestone_id,
                "wp_kind": "build", "depth": "surface", "depends_on": [first],
            })
        self.assertEqual(error["code"], "storage_error")
        self.assertEqual(self.revision(), before_revision)
        self.assertEqual(self.wp_rows(), before_rows)
        # The rolled-back insert also rolled back the milestone's WP counter, so the next WP takes seq 2.
        self.assertEqual(self.add_wp(milestone_id, "Retry"), f"{milestone_id}.WP2")

    def test_failed_milestone_add_creates_no_milestone(self) -> None:
        other = self.add_milestone("Second")
        before_revision = self.revision()
        before_ids = [m["id"] for m in self.poll()["milestones"]]
        with _injected_failure("add_milestone_dependency_in_tx"):
            error = self.failure("roadmap_add", {
                "entity": "milestone", "title": "Third", "mtype": "build", "depends_on": [other],
            })
        self.assertEqual(error["code"], "storage_error")
        self.assertEqual(self.revision(), before_revision)
        self.assertEqual([m["id"] for m in self.poll()["milestones"]], before_ids)
        # The failed milestone would have taken M2; the rolled-back allocation leaves it free for the retry.
        self.assertEqual(self.add_milestone("Retry"), "M2")


class CheckOrderTests(HandlerTestCase):
    def test_wp_add_field_errors_precede_unknown_milestone(self) -> None:
        cases = (
            ({"title": "y" * 61}, "title"),
            ({"wp_kind": "nope"}, "wp_kind"),
            ({"depth": "deep"}, "depth"),
        )
        for override, field in cases:
            with self.subTest(field=field):
                arguments = {
                    "entity": "wp", "title": "A", "milestone_id": "M9",
                    "wp_kind": "build", "depth": "surface", **override,
                }
                error = self.failure("roadmap_add", arguments)
                self.assertEqual(error["code"], "invalid_input")
                self.assertEqual(error["details"]["field"], field)

    def test_wp_add_with_valid_fields_reports_unknown_milestone(self) -> None:
        error = self.failure("roadmap_add", {
            "entity": "wp", "title": "A", "milestone_id": "M9", "wp_kind": "build", "depth": "surface",
        })
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "milestone", "id": "M9", "role": "target"})

    def test_plan_unknown_wp_update_target_precedes_milestone_cycle(self) -> None:
        first = self.add_milestone("First")
        second = self.add_milestone("Second", depends_on=[first])
        # first -> second -> first would be a dependency_cycle, but the unknown update target is checked first.
        error = self.failure("roadmap_plan", {
            "id": first,
            "depends_on": [second],
            "wp_updates": [{"id": f"{first}.WP9", "scope": "x"}],
        })
        self.assertEqual(error["code"], "unknown_id")
        self.assertEqual(error["details"], {"entity": "wp", "id": f"{first}.WP9", "role": "target"})


if __name__ == "__main__":
    import unittest

    unittest.main()
