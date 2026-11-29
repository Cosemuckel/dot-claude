"""Tests for the legacy ROADMAP.md importer: parse_legacy_roadmap and load_legacy_roadmap (M5 WP6).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The repository ROADMAP.md is parsed from disk. Fixtures are rendered in the legacy layout so that each
negative case changes exactly one thing. Temporary databases are created under the path in the
ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import get_args

_ROADMAP_DIR = Path(__file__).resolve().parent.parent
if str(_ROADMAP_DIR) not in sys.path:
    sys.path.insert(0, str(_ROADMAP_DIR))

import exporter  # noqa: E402
import importer  # noqa: E402
import store  # noqa: E402

from roadmap_support import repo_roadmap_md  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"

MS_COLUMNS = "| id | title | mtype | status | depends_on | scope |"
WP_COLUMNS = "| WP | title<=60 | kind | depth | deps | scope | calls | status |"
MS_SEPARATOR = "|---|---|---|---|---|---|"
WP_SEPARATOR = "|---|---|---|---|---|---|---|---|"

# (id, title, mtype, status, depends_on, scope)
BASE_MILESTONES = (
    ("M1", "Base one", "build", "done", "-", "-"),
    ("M2", "Base two", "build", "planned", "M1", "-"),
)
# (WP, title, kind, depth, deps, scope, calls, status)
BASE_WPS = {
    "M1": (
        ("WP1", "First WP", "build", "surface", "-", "docs/a.md", "3", "done"),
        ("WP2", "Second WP", "build", "surface", "WP1", "docs/b.md", "-", "todo"),
    ),
    "M2": (("WP1", "Third WP", "review", "full", "M1.WP2", "-", "4", "todo"),),
}


def matrix_text(milestones):
    """Render the dependency matrix from depends_on so it agrees with the milestone list."""
    ids = [m[0] for m in milestones]
    deps = {m[0]: ([] if m[4] == "-" else [t.strip() for t in m[4].split(",")]) for m in milestones}
    lines = ["| | " + " | ".join(ids) + " |", "|---" * (len(ids) + 1) + "|"]
    for row in ids:
        cells = ["x" if col in deps[row] else "." for col in ids]
        lines.append("| " + " | ".join([row] + cells) + " |")
    return "\n".join(lines)


def render(milestones=BASE_MILESTONES, wps=None, *, matrix=None):
    """Render a legacy ROADMAP.md with one WP section per milestone in the list."""
    wps = BASE_WPS if wps is None else wps
    out = ["# Roadmap", "<!-- milestones:start -->", MS_COLUMNS, MS_SEPARATOR]
    out += ["| " + " | ".join(m) + " |" for m in milestones]
    out += [
        "<!-- milestones:end -->",
        "<!-- matrix:start -->",
        "## Dependency matrix",
        matrix if matrix is not None else matrix_text(milestones),
        "<!-- matrix:end -->",
    ]
    for m in milestones:
        ms_id = m[0]
        out += [f"<!-- {ms_id}:start -->", f"## {ms_id} {m[1]}", "### WPs", WP_COLUMNS, WP_SEPARATOR]
        out += ["| " + " | ".join(w) + " |" for w in wps.get(ms_id, ())]
        out.append(f"<!-- {ms_id}:end -->")
    return "\n".join(out) + "\n"


def repo_text():
    """The repository ROADMAP.md as on disk. Repository tests assert contracts over the parsed rows, not counts."""
    return repo_roadmap_md().read_text(encoding="utf-8")


def repo_roadmap():
    return importer.parse_legacy_roadmap(repo_text())


def check_roadmap_invariants(tc, rm):
    """Contract checks that hold for any valid parsed roadmap, so the live ROADMAP.md can keep growing."""
    ms_ids = [m.id for m in rm.milestones]
    tc.assertEqual(len(set(ms_ids)), len(ms_ids), "milestone ids must be unique")
    for m in rm.milestones:
        tc.assertEqual(m.id, f"M{m.seq}", "milestone id must match its sequence number")
        tc.assertIn(m.id_series, ("milestone_short", "milestone_long"))
        tc.assertIn(m.status, get_args(store.MilestoneStatus), m.id)
        tc.assertIn(m.mtype, get_args(store.MilestoneType), m.id)
    short_seqs = [m.seq for m in rm.milestones if m.id_series == "milestone_short"]
    tc.assertEqual(short_seqs, list(range(1, len(short_seqs) + 1)), "short-series milestone ids must be sequential")
    ms_set = set(ms_ids)
    tc.assertEqual(set(rm.milestone_depends_on), ms_set)
    for ms_id, deps in rm.milestone_depends_on.items():
        tc.assertTrue(set(deps) <= ms_set, f"{ms_id} depends on an unknown milestone")
        tc.assertNotIn(ms_id, deps)
    for series in ("milestone_short", "milestone_long"):
        seqs = [m.seq for m in rm.milestones if m.id_series == series]
        tc.assertGreater(rm.next_values[series], max(seqs, default=0), f"{series} counter must exceed its max id")
    tc.assertEqual(set(rm.next_values), {"milestone_short", "milestone_long"})

    wp_ids = [w.id for w in rm.wps]
    tc.assertEqual(len(set(wp_ids)), len(wp_ids), "WP ids must be unique")
    wp_set = set(wp_ids)
    tc.assertEqual(set(rm.wp_depends_on), wp_set)
    for w in rm.wps:
        tc.assertIn(w.milestone_id, ms_set, w.id)
        tc.assertRegex(w.id, rf"^{w.milestone_id}\.WP[1-9]\d*$")
        tc.assertIn(w.kind, get_args(store.WpKind), w.id)
        tc.assertIn(w.depth, get_args(store.WpDepth), w.id)
        tc.assertIn(w.status, get_args(store.WpStatus), w.id)
        tc.assertLessEqual(len(w.title), importer.WP_TITLE_MAX, w.id)
        tc.assertTrue(w.calls is None or w.calls >= 0, w.id)
    for wp_id, deps in rm.wp_depends_on.items():
        tc.assertTrue(set(deps) <= wp_set, f"{wp_id} depends on an unknown WP")
        tc.assertNotIn(wp_id, deps)
    for m in rm.milestones:
        local = [int(w.id.rsplit(".WP", 1)[1]) for w in rm.wps if w.milestone_id == m.id]
        tc.assertEqual(m.next_wp_seq, max(local, default=0) + 1, f"{m.id} next_wp_seq must follow its highest WP")


def base_roadmap():
    return importer.parse_legacy_roadmap(render())


def _scratch_root():
    root = os.environ.get(SCRATCH_ENV)
    if root:
        Path(root).mkdir(parents=True, exist_ok=True)
        return root
    return None


class RepoRoadmapParseTests(unittest.TestCase):
    def test_repo_roadmap_parses_as_is(self):
        # The on-disk file must parse as-is, whatever milestones and WPs it currently lists.
        parsed = importer.read_legacy_roadmap(repo_roadmap_md())
        self.assertGreater(len(parsed.milestones), 0)
        check_roadmap_invariants(self, parsed)

    def test_repo_milestone_ids_series_and_status(self):
        rm = repo_roadmap()
        self.assertGreater(len(rm.milestones), 0)
        check_roadmap_invariants(self, rm)

    def test_repo_wp_counts_and_next_wp_seq(self):
        rm = repo_roadmap()
        check_roadmap_invariants(self, rm)
        counts = Counter(w.milestone_id for w in rm.wps)
        self.assertEqual(sum(counts.values()), len(rm.wps))
        self.assertTrue(set(counts) <= {m.id for m in rm.milestones})

    def test_repo_next_values(self):
        rm = repo_roadmap()
        check_roadmap_invariants(self, rm)
        self.assertEqual(set(rm.next_values), {"milestone_short", "milestone_long"})

    def test_repo_milestone_dependencies(self):
        rm = repo_roadmap()
        check_roadmap_invariants(self, rm)
        self.assertEqual(set(rm.milestone_depends_on), {m.id for m in rm.milestones})

    def test_repo_wp_dependencies(self):
        rm = repo_roadmap()
        check_roadmap_invariants(self, rm)
        self.assertEqual(set(rm.wp_depends_on), {w.id for w in rm.wps})

    def test_repo_wp_statuses_and_calls(self):
        rm = repo_roadmap()
        check_roadmap_invariants(self, rm)
        self.assertTrue(all(w.status in get_args(store.WpStatus) for w in rm.wps))


class ParseTests(unittest.TestCase):
    def test_base_fixture_parses_to_expected_rows(self):
        rm = base_roadmap()
        self.assertEqual(
            rm.milestones[0],
            importer.Milestone(
                id="M1",
                seq=1,
                id_series="milestone_short",
                title="Base one",
                mtype="build",
                status="done",
                description="",
                next_wp_seq=3,
                updated_revision=0,
            ),
        )
        self.assertEqual(dict(rm.milestone_depends_on), {"M1": (), "M2": ("M1",)})
        self.assertEqual(
            dict(rm.wp_depends_on),
            {"M1.WP1": (), "M1.WP2": ("M1.WP1",), "M2.WP1": ("M1.WP2",)},
        )
        self.assertEqual(rm.next_values, {"milestone_short": 3, "milestone_long": 1000})
        wp = {w.id: w for w in rm.wps}
        self.assertEqual(wp["M1.WP1"].calls, 3)
        self.assertIsNone(wp["M1.WP2"].calls)
        self.assertEqual(wp["M2.WP1"].kind, "review")
        self.assertEqual(wp["M2.WP1"].scope, "")

    def test_matrix_mismatch_marked_cell_missing(self):
        text = render().replace("| M2 | x | . |", "| M2 | . | . |")
        with self.assertRaisesRegex(importer.LegacyParseError, "matrix row M2 marks"):
            importer.parse_legacy_roadmap(text)

    def test_matrix_cell_not_x_or_dot_rejected(self):
        text = render().replace("| M1 | . | . |", "| M1 | . | X |")
        with self.assertRaisesRegex(importer.LegacyParseError, "matrix row M1 has cells"):
            importer.parse_legacy_roadmap(text)

    def test_unknown_milestone_dependency_rejected(self):
        ms = (("M1", "Base one", "build", "done", "-", "-"), ("M2", "Base two", "build", "planned", "M9", "-"))
        with self.assertRaisesRegex(importer.LegacyParseError, "unknown milestone dependency .M9."):
            importer.parse_legacy_roadmap(render(ms))

    def test_unknown_wp_dependency_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (
            ("WP1", "First WP", "build", "surface", "-", "-", "3", "done"),
            ("WP2", "Second WP", "build", "surface", "WP9", "-", "-", "todo"),
        )
        with self.assertRaisesRegex(importer.LegacyParseError, "unknown WP dependency .M1.WP9."):
            importer.parse_legacy_roadmap(render(wps=wps))

    def test_title_of_61_characters_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (("WP1", "x" * 61, "build", "surface", "-", "-", "3", "done"),)
        with self.assertRaisesRegex(importer.LegacyParseError, "M1.WP1 title is 61 characters"):
            importer.parse_legacy_roadmap(render(wps=wps))

    def test_title_of_60_characters_accepted(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (("WP1", "x" * 60, "build", "surface", "-", "-", "3", "done"),)
        wps["M2"] = (("WP1", "Third WP", "review", "full", "-", "-", "4", "todo"),)
        rm = importer.parse_legacy_roadmap(render(wps=wps))
        self.assertEqual(len(next(w for w in rm.wps if w.id == "M1.WP1").title), 60)

    def test_bad_wp_kind_enum_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (("WP1", "First WP", "feature", "surface", "-", "-", "3", "done"),)
        with self.assertRaisesRegex(importer.LegacyParseError, "M1.WP1 kind: .feature. is not one of"):
            importer.parse_legacy_roadmap(render(wps=wps))

    def test_duplicate_wp_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (
            ("WP1", "First WP", "build", "surface", "-", "-", "3", "done"),
            ("WP1", "Again", "build", "surface", "-", "-", "3", "done"),
        )
        with self.assertRaisesRegex(importer.LegacyParseError, "M1: duplicate WP1"):
            importer.parse_legacy_roadmap(render(wps=wps))

    def test_milestone_without_wp_section_has_no_wps(self):
        text = render()
        start = text.index("<!-- M2:start -->")
        end = text.index("<!-- M2:end -->") + len("<!-- M2:end -->\n")
        parsed = importer.parse_legacy_roadmap(text[:start] + text[end:])
        m2 = next(m for m in parsed.milestones if m.id == "M2")
        self.assertEqual(m2.next_wp_seq, 1)
        self.assertEqual([w.id for w in parsed.wps if w.milestone_id == "M2"], [])

    def test_wp_section_for_unlisted_milestone_rejected(self):
        text = render() + "<!-- M9:start -->\n## M9 stray\n<!-- M9:end -->\n"
        with self.assertRaisesRegex(importer.LegacyParseError, r"WP sections \['M9'\] have no milestone"):
            importer.parse_legacy_roadmap(text)

    def test_crlf_text_parses_identically_to_lf(self):
        # The parser accepts CRLF: table lines are stripped and section regexes span line endings.
        lf = render()
        crlf = lf.replace("\n", "\r\n")
        self.assertEqual(importer.parse_legacy_roadmap(crlf), importer.parse_legacy_roadmap(lf))


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="legacy_import_", dir=_scratch_root())
        self.conn = store.connect(Path(self.tmp) / "roadmap.db")
        store.migrate(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def counters(self):
        return dict(self.conn.execute("SELECT series, next_value FROM id_counter").fetchall())

    def assert_rejected_without_writes(self, rm, code):
        with self.assertRaises(store.StoreError) as ctx:
            importer.load_legacy_roadmap(self.conn, rm)
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(self.count("milestone"), 0)
        self.assertEqual(self.count("wp"), 0)
        self.assertEqual(store.get_revision(self.conn), 0)

    def test_repo_roadmap_row_counts_ids_and_counters(self):
        rm = repo_roadmap()
        revision = importer.load_legacy_roadmap(self.conn, rm)
        self.assertEqual(revision, 1)
        self.assertEqual(store.get_revision(self.conn), 1)
        self.assertEqual(self.count("milestone"), len(rm.milestones))
        self.assertEqual(self.count("wp"), len(rm.wps))
        self.assertEqual(self.count("milestone_dependency"), sum(len(v) for v in rm.milestone_depends_on.values()))
        self.assertEqual(self.count("wp_dependency"), sum(len(v) for v in rm.wp_depends_on.values()))
        ms_ids = {r[0] for r in self.conn.execute("SELECT id FROM milestone")}
        self.assertEqual(ms_ids, {m.id for m in rm.milestones})
        wp_ids = {r[0] for r in self.conn.execute("SELECT id FROM wp")}
        self.assertEqual(wp_ids, {w.id for w in rm.wps})
        seqs = dict(self.conn.execute("SELECT id, next_wp_seq FROM milestone").fetchall())
        self.assertEqual(seqs, {m.id: m.next_wp_seq for m in rm.milestones})
        self.assertEqual(self.counters(), dict(rm.next_values))
        revisions = {r[0] for r in self.conn.execute("SELECT updated_revision FROM wp")}
        self.assertEqual(revisions, {1})

    def test_load_bumps_existing_revision_by_one(self):
        self.conn.execute("UPDATE roadmap_state SET revision = 5 WHERE id = 1")
        revision = importer.load_legacy_roadmap(self.conn, base_roadmap())
        self.assertEqual(revision, 6)
        self.assertEqual(store.get_revision(self.conn), 6)

    def test_counter_above_imported_value_is_not_lowered(self):
        rm = repo_roadmap()
        high = {series: value + 10 for series, value in rm.next_values.items()}
        self.conn.execute("UPDATE id_counter SET next_value = ? WHERE series = 'milestone_short'", (high["milestone_short"],))
        self.conn.execute("UPDATE id_counter SET next_value = ? WHERE series = 'milestone_long'", (high["milestone_long"],))
        importer.load_legacy_roadmap(self.conn, rm)
        self.assertEqual(self.counters(), high)

    def test_rollback_on_primary_key_conflict_writes_nothing(self):
        self.conn.execute(
            "INSERT INTO milestone (id, seq, id_series, title, mtype, status, description, next_wp_seq,"
            " updated_revision) VALUES ('M3', 3, 'milestone_short', 'Existing', 'build', 'planned', '', 1, 0)"
        )
        with self.assertRaises(store.StoreError) as ctx:
            importer.load_legacy_roadmap(self.conn, repo_roadmap())
        self.assertEqual(ctx.exception.code, "storage_error")
        self.assertEqual(self.count("milestone"), 1)
        self.assertEqual(self.count("wp"), 0)
        self.assertEqual(self.count("milestone_dependency"), 0)
        self.assertEqual(self.count("wp_dependency"), 0)
        self.assertEqual(store.get_revision(self.conn), 0)
        self.assertEqual(self.counters(), {"milestone_short": 1, "milestone_long": 1000})

    def test_milestone_cycle_rejected(self):
        ms = (("M1", "A", "build", "planned", "M2", "-"), ("M2", "B", "build", "planned", "M1", "-"))
        rm = importer.parse_legacy_roadmap(render(ms, wps={}))
        self.assert_rejected_without_writes(rm, "dependency_cycle")

    def test_milestone_self_edge_rejected(self):
        ms = (("M1", "A", "build", "planned", "M1", "-"),)
        rm = importer.parse_legacy_roadmap(render(ms, wps={}))
        self.assert_rejected_without_writes(rm, "dependency_cycle")

    def test_wp_cycle_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (
            ("WP1", "First WP", "build", "surface", "WP2", "-", "3", "done"),
            ("WP2", "Second WP", "build", "surface", "WP1", "-", "-", "todo"),
        )
        rm = importer.parse_legacy_roadmap(render(wps=wps))
        self.assert_rejected_without_writes(rm, "dependency_cycle")

    def test_wp_self_edge_rejected(self):
        wps = dict(BASE_WPS)
        wps["M1"] = (("WP1", "First WP", "build", "surface", "WP1", "-", "3", "done"),)
        wps["M2"] = (("WP1", "Third WP", "review", "full", "-", "-", "4", "todo"),)
        rm = importer.parse_legacy_roadmap(render(wps=wps))
        self.assert_rejected_without_writes(rm, "dependency_cycle")

    def test_dangling_milestone_edge_rejected(self):
        rm = dataclasses.replace(base_roadmap(), milestone_depends_on={"M1": (), "M2": ("M9",)})
        self.assert_rejected_without_writes(rm, "unknown_id")

    def test_dangling_wp_edge_rejected(self):
        base = base_roadmap()
        wp_deps = dict(base.wp_depends_on)
        wp_deps["M1.WP2"] = ("M1.WP9",)
        rm = dataclasses.replace(base, wp_depends_on=wp_deps)
        self.assert_rejected_without_writes(rm, "unknown_id")


class PipeEscapeTests(unittest.TestCase):
    """A literal pipe in a cell is written as \\| by the exporter and must read back as one pipe."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="legacy_pipe_", dir=_scratch_root())
        self.conn = store.connect(Path(self.tmp) / "roadmap.db")
        store.migrate(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_escaped_pipe_in_wp_title_parses_to_literal_pipe(self):
        wps = {"M1": (("WP1", "Pipe \\| title", "build", "surface", "-", "docs/a.md", "3", "done"),)}
        rm = importer.parse_legacy_roadmap(render(wps=wps))
        self.assertEqual([w.title for w in rm.wps if w.id == "M1.WP1"], ["Pipe | title"])

    def test_pipe_in_wp_title_round_trips_through_exported_markdown(self):
        ms = store.insert_milestone(self.conn, series="milestone_short", title="Pipes", mtype="build", status="planned")
        wp = store.insert_wp(self.conn, ms.id, title="A | B", kind="build", depth="surface", status="todo")
        rm = importer.parse_legacy_roadmap(exporter.export_markdown(self.conn))
        self.assertEqual([w.title for w in rm.wps if w.id == wp.id], ["A | B"])


if __name__ == "__main__":
    unittest.main()
