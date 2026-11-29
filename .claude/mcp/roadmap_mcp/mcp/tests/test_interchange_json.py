"""Tests for the canonical JSON interchange: export_json and import_json (M5 WP3), and JSON round-trips (M5 WP7).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The fixture is built through the store API so each test controls one property. The repository ROADMAP.md is used only
where a test needs real legacy content, and its counts are read from the parser rather than hard-coded, because the
file changes as the roadmap progresses. Temporary databases are created under the path in the ROADMAP_TEST_SCRATCH
environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

_ROADMAP_DIR = Path(__file__).resolve().parent.parent
if str(_ROADMAP_DIR) not in sys.path:
    sys.path.insert(0, str(_ROADMAP_DIR))

import importer  # noqa: E402
import interchange  # noqa: E402
import store  # noqa: E402

from roadmap_support import repo_roadmap_md  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
EMPTY_DOCUMENT = '{\n  "format": "roadmap-mcp-interchange",\n  "format_version": 1,\n  "milestones": []\n}\n'
MILESTONE_KEYS = {
    "id",
    "seq",
    "id_series",
    "title",
    "mtype",
    "status",
    "description",
    "next_wp_seq",
    "depends_on",
    "caveats",
    "wps",
}
WP_KEYS = {"id", "seq", "title", "kind", "depth", "scope", "calls", "status", "depends_on", "caveats"}
CAVEAT_KEYS = {"kind", "text", "state"}


def _scratch_root() -> str | None:
    root = os.environ.get(SCRATCH_ENV)
    if root:
        Path(root).mkdir(parents=True, exist_ok=True)
        return root
    return None


def build_fixture(conn: sqlite3.Connection) -> None:
    """Populate a store with every field the document carries: both series, deps, and caveats in both states."""
    m1 = store.insert_milestone(
        conn, series="milestone_short", title="Base one", mtype="build", status="done", description="docs/base"
    )
    m2 = store.insert_milestone(conn, series="milestone_short", title="Base two", mtype="audit", status="in-progress")
    m3 = store.insert_milestone(conn, series="milestone_long", title="Long fix", mtype="build", status="blocked")
    a = store.insert_wp(
        conn, m1.id, title="First", kind="build", depth="surface", scope="docs/a.md", calls=3, status="done"
    )
    b = store.insert_wp(conn, m1.id, title="Second", kind="build", depth="surface", status="todo")
    c = store.insert_wp(conn, m2.id, title="Third", kind="review", depth="full", calls=4, status="blocked")
    store.add_wp_dependency(conn, b.id, a.id)
    store.add_wp_dependency(conn, c.id, a.id)
    store.add_milestone_dependency(conn, m2.id, m1.id)
    store.add_milestone_dependency(conn, m3.id, m1.id)
    store.add_milestone_dependency(conn, m3.id, m2.id)
    # Two open caveats on one owner: the document keeps creation order, not sorted order.
    store.insert_caveat(conn, kind="note", text="Beta note", milestone_id=m1.id)
    store.insert_caveat(conn, kind="note", text="Alpha note", milestone_id=m1.id)
    store.insert_caveat(conn, kind="risk", text="Open risk", wp_id=c.id)
    resolved = store.insert_caveat(conn, kind="blocker", text="Settled blocker", milestone_id=m2.id)
    store.update_caveat(conn, resolved.id, requested_state="resolved")


def ms_doc(seq: int, series: str = "milestone_short", **overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": f"M{seq}",
        "seq": seq,
        "id_series": series,
        "title": f"Milestone {seq}",
        "mtype": "build",
        "status": "planned",
        "description": "",
        "next_wp_seq": 2,
        "depends_on": [],
        "caveats": [],
        "wps": [],
    }
    doc.update(overrides)
    return doc


def wp_doc(milestone_id: str, seq: int, **overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": f"{milestone_id}.WP{seq}",
        "seq": seq,
        "title": f"WP {seq}",
        "kind": "build",
        "depth": "surface",
        "scope": "",
        "calls": None,
        "status": "todo",
        "depends_on": [],
        "caveats": [],
    }
    doc.update(overrides)
    return doc


def base_document() -> dict[str, Any]:
    """One milestone with one WP: the smallest valid document."""
    ms = ms_doc(1, wps=[wp_doc("M1", 1)])
    return {"format": "roadmap-mcp-interchange", "format_version": 1, "milestones": [ms]}


def state(conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Every table the import writes, so a rejected import can be shown to leave nothing behind."""
    counts = tuple(
        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("milestone", "wp", "milestone_dependency", "wp_dependency", "caveat")
    )
    counters = tuple(conn.execute("SELECT series, next_value FROM id_counter ORDER BY series").fetchall())
    return (store.get_revision(conn), counts, counters)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="interchange_json_", dir=_scratch_root())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = self.open_store("source.db")

    def open_store(self, name: str) -> sqlite3.Connection:
        conn = store.connect(Path(self.tmp) / name)
        self.addCleanup(conn.close)
        store.migrate(conn)
        return conn


class ExportTests(StoreCase):
    def test_empty_store_exports_canonical_empty_document(self) -> None:
        self.assertEqual(interchange.export_json(self.conn), EMPTY_DOCUMENT)

    def test_document_shape_and_fields(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        doc = json.loads(text)
        self.assertEqual(set(doc), {"format", "format_version", "milestones"})
        self.assertEqual(doc["format"], "roadmap-mcp-interchange")
        self.assertEqual(doc["format_version"], 1)
        self.assertEqual([m["id"] for m in doc["milestones"]], ["M1", "M2", "M1000"])

        m1, m2, m3 = doc["milestones"]
        self.assertEqual(set(m1), MILESTONE_KEYS)
        self.assertEqual(m1["description"], "docs/base")
        self.assertEqual(m1["caveats"], [
            {"kind": "note", "text": "Beta note", "state": "open"},
            {"kind": "note", "text": "Alpha note", "state": "open"},
        ])
        self.assertEqual(m2["depends_on"], ["M1"])
        self.assertEqual(m2["caveats"], [{"kind": "blocker", "text": "Settled blocker", "state": "resolved"}])
        self.assertEqual(m3["id_series"], "milestone_long")
        self.assertEqual(m3["depends_on"], ["M1", "M2"])
        self.assertEqual(m3["wps"], [])

        wp_a, wp_b = m1["wps"]
        self.assertEqual(set(wp_a), WP_KEYS)
        self.assertEqual(wp_a["calls"], 3)
        self.assertIsNone(wp_b["calls"])
        self.assertEqual(wp_b["depends_on"], ["M1.WP1"])
        (wp_c,) = m2["wps"]
        # build_fixture adds a cross-milestone dependency: M2.WP1 depends on M1.WP1.
        self.assertEqual(wp_c["depends_on"], ["M1.WP1"])
        self.assertEqual(wp_c["caveats"], [{"kind": "risk", "text": "Open risk", "state": "open"}])
        self.assertEqual(set(wp_c["caveats"][0]), CAVEAT_KEYS)

    def test_document_carries_no_revisions_or_row_ids(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        for forbidden in ("revision", "caveat_id", "created_", "updated_"):
            self.assertNotIn(forbidden, text)

    def test_canonical_form_is_lf_with_one_trailing_newline(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("}\n"))
        self.assertFalse(text.endswith("\n\n"))

    def test_non_ascii_text_is_written_unescaped(self) -> None:
        store.insert_milestone(self.conn, series="milestone_short", title="Ünïcode ✓", mtype="build")
        text = interchange.export_json(self.conn)
        self.assertIn("Ünïcode ✓", text)
        self.assertEqual(json.loads(text)["milestones"][0]["title"], "Ünïcode ✓")

    def test_export_is_deterministic_and_read_only(self) -> None:
        build_fixture(self.conn)
        before = state(self.conn)
        first = interchange.export_json(self.conn)
        self.assertEqual(interchange.export_json(self.conn), first)
        self.assertEqual(state(self.conn), before)

    def test_export_rejects_connection_already_in_transaction(self) -> None:
        self.conn.execute("BEGIN")
        self.addCleanup(self.conn.rollback)
        with self.assertRaises(RuntimeError):
            interchange.export_json(self.conn)


class ImportAcceptanceTests(StoreCase):
    def test_empty_document_imports_as_noop(self) -> None:
        before = state(self.conn)
        revision = interchange.import_json(self.conn, EMPTY_DOCUMENT)
        self.assertEqual(revision, store.get_revision(self.conn))
        self.assertEqual(state(self.conn), before)

    def test_compact_text_imports_and_exports_to_canonical_text(self) -> None:
        build_fixture(self.conn)
        canonical = interchange.export_json(self.conn)
        compact = json.dumps(json.loads(canonical))
        target = self.open_store("compact.db")
        interchange.import_json(target, compact)
        self.assertEqual(interchange.export_json(target), canonical)


class ImportRejectionTests(StoreCase):
    """Each rejected document must raise before any row is written."""

    def assert_input_rejected(self, mutate: Callable[[dict[str, Any]], None], pattern: str) -> None:
        document = base_document()
        mutate(document)
        before = state(self.conn)
        with self.assertRaisesRegex(interchange.InterchangeError, pattern):
            interchange.import_json(self.conn, json.dumps(document))
        self.assertEqual(state(self.conn), before)

    def assert_store_rejected(self, mutate: Callable[[dict[str, Any]], None], code: str) -> None:
        document = base_document()
        mutate(document)
        before = state(self.conn)
        with self.assertRaises(store.StoreError) as ctx:
            interchange.import_json(self.conn, json.dumps(document))
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(state(self.conn), before)

    def test_malformed_json_text(self) -> None:
        before = state(self.conn)
        with self.assertRaisesRegex(interchange.InterchangeError, "not valid JSON"):
            interchange.import_json(self.conn, "{")
        self.assertEqual(state(self.conn), before)

    def test_duplicate_json_key_is_refused(self) -> None:
        text = (
            '{"format": "roadmap-mcp-interchange", "format": "roadmap-mcp-interchange",'
            ' "format_version": 1, "milestones": []}'
        )
        with self.assertRaisesRegex(interchange.InterchangeError, "duplicate JSON key 'format'"):
            interchange.import_json(self.conn, text)

    def test_non_standard_constant_is_refused(self) -> None:
        text = '{"format": "roadmap-mcp-interchange", "format_version": NaN, "milestones": []}'
        with self.assertRaisesRegex(interchange.InterchangeError, "non-standard JSON constant NaN"):
            interchange.import_json(self.conn, text)

    def test_top_level_array_is_refused(self) -> None:
        with self.assertRaisesRegex(interchange.InterchangeError, "document must be an object"):
            interchange.import_json(self.conn, "[]")

    def test_wrong_format_name(self) -> None:
        self.assert_input_rejected(lambda d: d.update(format="other"), "document.format must be")

    def test_wrong_format_version(self) -> None:
        self.assert_input_rejected(lambda d: d.update(format_version=2), "format_version must be 1")

    def test_format_version_must_be_integer(self) -> None:
        self.assert_input_rejected(lambda d: d.update(format_version="1"), "format_version must be an integer")

    def test_missing_top_level_key(self) -> None:
        self.assert_input_rejected(lambda d: d.pop("milestones"), r"missing keys \['milestones'\]")

    def test_unknown_top_level_key(self) -> None:
        self.assert_input_rejected(lambda d: d.update(extra=1), r"unknown keys \['extra'\]")

    def test_milestones_must_be_array(self) -> None:
        self.assert_input_rejected(lambda d: d.update(milestones={}), "milestones must be an array")

    def test_milestone_must_be_object(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"].__setitem__(0, "M1"), r"milestones\[0\] must be an object")

    def test_milestone_id_must_match_series_and_seq(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0].update(id="M2"), "must be 'M1'")

    def test_milestone_seq_bool_is_not_an_integer(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0].update(seq=True), "seq must be an integer >= 1")

    def test_long_series_rejects_short_range_seq(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0].update(id_series="milestone_long"), r"milestones\[0\]"
        )

    def test_unknown_id_series(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0].update(id_series="milestone_medium"), "id_series must be one of"
        )

    def test_unknown_milestone_type(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0].update(mtype="feature"), "mtype must be one of")

    def test_unknown_milestone_status(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0].update(status="finished"), "status must be one of")

    def test_description_must_be_string(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0].update(description=5), "description must be a string")

    def test_next_wp_seq_must_exceed_highest_wp_seq(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0].update(next_wp_seq=1), "next_wp_seq must be above the highest WP seq"
        )

    def test_duplicate_wp_seq_in_milestone(self) -> None:
        def mutate(d: dict[str, Any]) -> None:
            d["milestones"][0]["wps"].append(wp_doc("M1", 1))

        self.assert_input_rejected(mutate, "WP seq values must be unique")

    def test_duplicate_milestone_id(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"].append(copy.deepcopy(d["milestones"][0])), "milestone IDs must be unique"
        )

    def test_milestone_dependency_repeats(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0].update(depends_on=["M1", "M1"]), "depends_on must not repeat an ID"
        )

    def test_wp_id_must_match_milestone_and_seq(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0]["wps"][0].update(id="M1.WP9"), "must be 'M1.WP1'")

    def test_wp_title_of_61_characters_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["wps"][0].update(title="x" * 61), "title must be 1 to 60 characters"
        )

    def test_wp_title_empty_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["wps"][0].update(title=""), "title must be 1 to 60 characters"
        )

    def test_wp_kind_enum(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0]["wps"][0].update(kind="feature"), "kind must be one of")

    def test_wp_depth_enum(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0]["wps"][0].update(depth="deep"), "depth must be one of")

    def test_wp_status_enum(self) -> None:
        self.assert_input_rejected(lambda d: d["milestones"][0]["wps"][0].update(status="open"), "status must be one of")

    def test_wp_calls_negative_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["wps"][0].update(calls=-1), "calls must be an integer >= 0"
        )

    def test_wp_calls_string_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["wps"][0].update(calls="3"), "calls must be an integer >= 0"
        )

    def test_caveat_kind_enum(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["caveats"].append({"kind": "bug", "text": "x", "state": "open"}),
            "kind must be one of blocker, risk, note",
        )

    def test_caveat_state_enum(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["wps"][0]["caveats"].append({"kind": "note", "text": "x", "state": "closed"}),
            "state must be one of open, resolved",
        )

    def test_caveat_text_empty_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["caveats"].append({"kind": "note", "text": "", "state": "open"}),
            "text must be 1 to 500 characters",
        )

    def test_caveat_text_of_501_characters_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["caveats"].append({"kind": "note", "text": "x" * 501, "state": "open"}),
            "text must be 1 to 500 characters",
        )

    def test_caveat_with_extra_key_rejected(self) -> None:
        self.assert_input_rejected(
            lambda d: d["milestones"][0]["caveats"].append({"kind": "note", "text": "x", "state": "open", "id": 5}),
            r"unknown keys \['id'\]",
        )

    def test_unknown_milestone_dependency_rejected_by_engine(self) -> None:
        self.assert_store_rejected(lambda d: d["milestones"][0].update(depends_on=["M9"]), "unknown_id")

    def test_milestone_self_dependency_is_a_cycle(self) -> None:
        self.assert_store_rejected(lambda d: d["milestones"][0].update(depends_on=["M1"]), "dependency_cycle")

    def test_unknown_wp_dependency_rejected_by_engine(self) -> None:
        self.assert_store_rejected(lambda d: d["milestones"][0]["wps"][0].update(depends_on=["M1.WP9"]), "unknown_id")

    def test_wp_cycle_rejected_by_engine(self) -> None:
        def mutate(d: dict[str, Any]) -> None:
            ms = d["milestones"][0]
            ms["wps"] = [wp_doc("M1", 1, depends_on=["M1.WP2"]), wp_doc("M1", 2, depends_on=["M1.WP1"])]
            ms["next_wp_seq"] = 3

        self.assert_store_rejected(mutate, "dependency_cycle")

    def test_non_empty_target_is_refused(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        before = state(self.conn)
        with self.assertRaisesRegex(interchange.InterchangeError, "already has milestones"):
            interchange.import_json(self.conn, text)
        self.assertEqual(state(self.conn), before)


class ImportEffectTests(StoreCase):
    def test_import_returns_revision_and_stamps_rows(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        target = self.open_store("target.db")
        revision = interchange.import_json(target, text)
        self.assertEqual(revision, 1)
        self.assertEqual(store.get_revision(target), 1)
        stamps = {r[0] for r in target.execute("SELECT updated_revision FROM wp")}
        self.assertEqual(stamps, {1})

    def test_counters_follow_imported_series(self) -> None:
        build_fixture(self.conn)
        target = self.open_store("target.db")
        interchange.import_json(target, interchange.export_json(self.conn))
        counters = dict(target.execute("SELECT series, next_value FROM id_counter").fetchall())
        self.assertEqual(counters, {"milestone_short": 3, "milestone_long": 1001})
        self.assertEqual(store.insert_milestone(target, series="milestone_short", title="New", mtype="build").id, "M3")
        self.assertEqual(store.insert_milestone(target, series="milestone_long", title="New", mtype="build").id, "M1001")

    def test_imported_dependencies_and_caveats_match_source(self) -> None:
        build_fixture(self.conn)
        target = self.open_store("target.db")
        interchange.import_json(target, interchange.export_json(self.conn))
        self.assertEqual(store.list_milestone_dependencies(target, "M1000"), ["M1", "M2"])
        self.assertEqual(store.list_wp_dependencies(target, "M1.WP2"), ["M1.WP1"])
        states = sorted(c.state for c in store.list_caveats(target, milestone_id="M2"))
        self.assertEqual(states, ["resolved"])


class RoundTripTests(StoreCase):
    def test_export_import_export_is_byte_identical(self) -> None:
        build_fixture(self.conn)
        text = interchange.export_json(self.conn)
        target = self.open_store("target.db")
        interchange.import_json(target, text)
        self.assertEqual(interchange.export_json(target), text)

    def test_repo_roadmap_round_trip_is_byte_identical(self) -> None:
        importer.load_legacy_roadmap(self.conn, importer.read_legacy_roadmap(repo_roadmap_md()))
        text = interchange.export_json(self.conn)
        target = self.open_store("target.db")
        interchange.import_json(target, text)
        self.assertEqual(interchange.export_json(target), text)

    def test_empty_round_trip(self) -> None:
        target = self.open_store("target.db")
        interchange.import_json(target, interchange.export_json(self.conn))
        self.assertEqual(interchange.export_json(target), EMPTY_DOCUMENT)


if __name__ == "__main__":
    unittest.main()
