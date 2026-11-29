"""Tests for the legacy Markdown exporter: export_markdown and render_markdown (M5 WP4), and Markdown round-trips (M5 WP7).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The exporter output is compared as exact text for a small fixture, and round-tripped through the legacy parser for both
the fixture and the repository ROADMAP.md. Repository comparisons are parser-to-parser, never hard-coded counts, because
the file changes as the roadmap progresses. Temporary databases are created under the path in the ROADMAP_TEST_SCRATCH
environment variable when it is set, otherwise under the system temp directory.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_ROADMAP_DIR = Path(__file__).resolve().parent.parent
if str(_ROADMAP_DIR) not in sys.path:
    sys.path.insert(0, str(_ROADMAP_DIR))

import exporter  # noqa: E402
import importer  # noqa: E402
import store  # noqa: E402

from roadmap_support import repo_roadmap_md  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"

WP_HEADER = "| WP | title<=60 | kind | depth | deps | scope | calls | status |"
WP_SEPARATOR = "|---|---|---|---|---|---|---|---|"

EMPTY_MARKDOWN = "\n".join(
    [
        "# Roadmap",
        "<!-- milestones:start -->",
        "| id | title | mtype | status | depends_on | scope |",
        "|---|---|---|---|---|---|",
        "<!-- milestones:end -->",
        "<!-- matrix:start -->",
        "## Dependency matrix",
        "| |",
        "|---|",
        "<!-- matrix:end -->",
    ]
)
FIXTURE_MARKDOWN = "\n".join(
    [
        "# Roadmap",
        "<!-- milestones:start -->",
        "| id | title | mtype | status | depends_on | scope |",
        "|---|---|---|---|---|---|",
        "| M1 | Base one | build | done | - | docs/base |",
        "| M2 | Base two | audit | in-progress | M1 |  |",
        "| M3 | Gate three | build | blocked | M1,M2 | docs/three |",
        "<!-- milestones:end -->",
        "<!-- matrix:start -->",
        "## Dependency matrix",
        "| | M1 | M2 | M3 |",
        "|---|---|---|---|",
        "| M1 | . | . | . |",
        "| M2 | x | . | . |",
        "| M3 | x | x | . |",
        "<!-- matrix:end -->",
        "<!-- M1:start -->",
        "## M1 Base one",
        "### WPs",
        WP_HEADER,
        WP_SEPARATOR,
        "| WP1 | First | build | surface | - | docs/a.md | 3 | done |",
        "| WP2 | Second | build | surface | WP1 |  | - | todo |",
        "<!-- M1:end -->",
        "<!-- M2:start -->",
        "## M2 Base two",
        "### WPs",
        WP_HEADER,
        WP_SEPARATOR,
        "| WP1 | Third | review | full | M1.WP1 |  | 4 | blocked |",
        "<!-- M2:end -->",
        "<!-- M3:start -->",
        "## M3 Gate three",
        "### WPs",
        WP_HEADER,
        WP_SEPARATOR,
        "| WP1 | Fourth | build | surface | M1.WP2,M2.WP1 | docs/d | - | dropped |",
        "<!-- M3:end -->",
    ]
) + "\n"


def _scratch_root() -> str | None:
    root = os.environ.get(SCRATCH_ENV)
    if root:
        Path(root).mkdir(parents=True, exist_ok=True)
        return root
    return None


def build_fixture(conn: sqlite3.Connection) -> None:
    """The store behind FIXTURE_MARKDOWN. Caveats are attached but must not appear in the Markdown."""
    m1 = store.insert_milestone(
        conn, series="milestone_short", title="Base one", mtype="build", status="done", description="docs/base"
    )
    m2 = store.insert_milestone(conn, series="milestone_short", title="Base two", mtype="audit", status="in-progress")
    m3 = store.insert_milestone(
        conn, series="milestone_short", title="Gate three", mtype="build", status="blocked", description="docs/three"
    )
    a = store.insert_wp(conn, m1.id, title="First", kind="build", depth="surface", scope="docs/a.md", calls=3, status="done")
    b = store.insert_wp(conn, m1.id, title="Second", kind="build", depth="surface", status="todo")
    c = store.insert_wp(conn, m2.id, title="Third", kind="review", depth="full", calls=4, status="blocked")
    d = store.insert_wp(
        conn, m3.id, title="Fourth", kind="build", depth="surface", scope="docs/d", status="dropped"
    )
    store.add_wp_dependency(conn, b.id, a.id)
    store.add_wp_dependency(conn, c.id, a.id)
    store.add_wp_dependency(conn, d.id, b.id)
    store.add_wp_dependency(conn, d.id, c.id)
    store.add_milestone_dependency(conn, m2.id, m1.id)
    store.add_milestone_dependency(conn, m3.id, m1.id)
    store.add_milestone_dependency(conn, m3.id, m2.id)
    store.insert_caveat(conn, kind="risk", text="Hidden open risk", wp_id=c.id)
    resolved = store.insert_caveat(conn, kind="blocker", text="Hidden blocker", milestone_id=m2.id)
    store.update_caveat(conn, resolved.id, requested_state="resolved")


def _normalised_parse(text: str) -> tuple[Any, ...]:
    """Parser output reduced to the legacy fields both sides must agree on, in an order-insensitive form."""
    parsed = importer.parse_legacy_roadmap(text)
    milestones = sorted((m.id, m.title, m.mtype, m.status, m.description) for m in parsed.milestones)
    wps = sorted(
        (w.id, w.title, w.kind, w.depth, w.status, w.scope, w.calls) for w in parsed.wps
    )
    milestone_deps = sorted((k, tuple(sorted(v))) for k, v in parsed.milestone_depends_on.items())
    wp_deps = sorted((k, tuple(sorted(v))) for k, v in parsed.wp_depends_on.items())
    return milestones, wps, milestone_deps, wp_deps


class ExporterCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="exporter_markdown_", dir=_scratch_root())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = self.open_store("source.db")

    def open_store(self, name: str) -> sqlite3.Connection:
        conn = store.connect(Path(self.tmp) / name)
        self.addCleanup(conn.close)
        store.migrate(conn)
        return conn


class RenderTests(ExporterCase):
    def test_empty_store_renders_skeleton(self) -> None:
        self.assertEqual(exporter.export_markdown(self.conn), EMPTY_MARKDOWN + "\n")

    def test_fixture_renders_exact_legacy_layout(self) -> None:
        build_fixture(self.conn)
        self.assertEqual(exporter.export_markdown(self.conn), FIXTURE_MARKDOWN)

    def test_caveats_are_not_rendered(self) -> None:
        build_fixture(self.conn)
        text = exporter.export_markdown(self.conn)
        self.assertNotIn("Hidden", text)

    def test_output_uses_lf_and_ends_with_one_newline(self) -> None:
        build_fixture(self.conn)
        text = exporter.export_markdown(self.conn)
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("<!-- M3:end -->\n"))

    def test_pipe_in_cell_is_escaped(self) -> None:
        # Escaped so a literal pipe cannot open a new column in the rendered table.
        store.insert_milestone(self.conn, series="milestone_short", title="A | B", mtype="build")
        text = exporter.export_markdown(self.conn)
        self.assertIn("| M1 | A \\| B | build | planned | - |  |", text)

    def test_render_rejects_levels_without_wp_fields(self) -> None:
        for level in ("L0", "L1"):
            with self.subTest(level=level):
                with self.assertRaisesRegex(ValueError, "needs an L2 or L3 projection"):
                    exporter.render_markdown({"level": level, "milestones": []})

    def test_render_rejects_missing_level(self) -> None:
        with self.assertRaisesRegex(ValueError, "needs an L2 or L3 projection"):
            exporter.render_markdown({"milestones": []})


class MarkdownRoundTripTests(ExporterCase):
    def test_fixture_round_trips_through_legacy_parser(self) -> None:
        build_fixture(self.conn)
        exported = exporter.export_markdown(self.conn)
        parsed = importer.parse_legacy_roadmap(exported)
        by_id = {m.id: m for m in parsed.milestones}
        self.assertEqual(by_id["M3"].description, "docs/three")
        self.assertEqual(by_id["M3"].status, "blocked")
        self.assertEqual(tuple(sorted(parsed.milestone_depends_on["M3"])), ("M1", "M2"))
        self.assertEqual(tuple(parsed.wp_depends_on["M3.WP1"]), ("M1.WP2", "M2.WP1"))
        self.assertEqual(_normalised_parse(exported), _normalised_parse(FIXTURE_MARKDOWN))

    def test_store_state_matches_parsed_export(self) -> None:
        build_fixture(self.conn)
        parsed = importer.parse_legacy_roadmap(exporter.export_markdown(self.conn))
        stored = {m.id: m for m in store.list_milestones(self.conn)}
        for m in parsed.milestones:
            with self.subTest(milestone=m.id):
                s = stored[m.id]
                self.assertEqual((m.title, m.mtype, m.status, m.description), (s.title, s.mtype, s.status, s.description))
        parsed_wps = {w.id: w for w in parsed.wps}
        stored_wps = [w for m in stored.values() for w in store.list_wps(self.conn, m.id)]
        self.assertEqual(len(stored_wps), len(parsed_wps))
        for wp in stored_wps:
            with self.subTest(wp=wp.id):
                self.assertEqual(
                    (parsed_wps[wp.id].scope, parsed_wps[wp.id].calls, parsed_wps[wp.id].status),
                    (wp.scope, wp.calls, wp.status),
                )

    def test_repo_roadmap_export_reparses_to_same_legacy_content(self) -> None:
        importer.load_legacy_roadmap(self.conn, importer.read_legacy_roadmap(repo_roadmap_md()))
        exported = exporter.export_markdown(self.conn)
        original = importer.read_legacy_roadmap(repo_roadmap_md())
        reparsed = importer.parse_legacy_roadmap(exported)
        self.assertEqual(len(reparsed.milestones), len(original.milestones))
        self.assertEqual(len(reparsed.wps), len(original.wps))
        self.assertEqual(_normalised_parse(exported), _normalised_parse(repo_roadmap_md().read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
