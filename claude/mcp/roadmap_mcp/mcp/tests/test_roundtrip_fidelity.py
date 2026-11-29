"""Round-trip fidelity between ROADMAP.md (legacy Markdown), the store, and the canonical JSON interchange (M6 WP4).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

test_interchange_json.py and test_exporter_markdown.py check each format's own rules. This module chains them:
Markdown -> store -> JSON -> store -> Markdown, and JSON -> store -> JSON. Equality is checked on stored rows,
dependency edges, and ID counters, not only on exported text. The edge content is synthetic: pipes, backslashes,
unicode, a title at the 60-character WP limit, the '-' empty marker, dense dependency graphs, and every enum value
from store.

Known lossy steps are asserted as documented behaviour. A newline in a title becomes a space in Markdown, a literal
'-' description reads back as empty, an empty store has no Markdown form, caveats are absent from Markdown, and a
cell's leading or trailing spaces are trimmed. The live ROADMAP.md checks derive every expected value from the parser,
never from fixed counts. Temporary databases are created under the path in ROADMAP_TEST_SCRATCH when it is set,
otherwise under the system temp directory.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, get_args

_ROADMAP_DIR = Path(__file__).resolve().parent.parent
if str(_ROADMAP_DIR) not in sys.path:
    sys.path.insert(0, str(_ROADMAP_DIR))

import engine  # noqa: E402
import exporter  # noqa: E402
import importer  # noqa: E402
import interchange  # noqa: E402
import store  # noqa: E402

from roadmap_support import repo_roadmap_md  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"

STATUSES: tuple[str, ...] = get_args(store.MilestoneStatus)
MILESTONE_TYPES: tuple[str, ...] = get_args(store.MilestoneType)
KINDS: tuple[str, ...] = get_args(store.WpKind)
DEPTHS: tuple[str, ...] = get_args(store.WpDepth)
WP_STATUSES: tuple[str, ...] = get_args(store.WpStatus)
CAVEAT_KINDS: tuple[str, ...] = get_args(store.CaveatKind)

WP_TITLE_MAX = 60
CAVEAT_TEXT_MAX = 500
LONG_ID = f"M{engine.LONG_SERIES_FIRST}"
DESCRIPTIONS = ("", "-", "Line one\nLine two", "  padded  ", "docs/ü/x.md", "tab\there", "pipe | here", "☃ snow")

MS_HEADER = "| id | title | mtype | status | depends_on | scope |"
MS_SEPARATOR = "|---|---|---|---|---|---|"
WP_HEADER = "| WP | title<=60 | kind | depth | deps | scope | calls | status |"
WP_SEPARATOR = "|---|---|---|---|---|---|---|---|"


def canonical_text(document: Any) -> str:
    # The canonical form documented in interchange.py: UTF-8 text, two-space indent, sorted keys, LF, one newline.
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _cell_list(tokens: list[str]) -> str:
    return ",".join(tokens) or "-"


def legacy_text(milestones: list[dict[str, Any]], wps: dict[str, list[dict[str, Any]]]) -> str:
    """Write a legacy ROADMAP.md from raw cell text. Cells are used exactly as given, so escapes are the caller's job."""
    ids = [m["id"] for m in milestones]
    lines = ["# Roadmap", "<!-- milestones:start -->", MS_HEADER, MS_SEPARATOR]
    for m in milestones:
        lines.append(
            f"| {m['id']} | {m['title']} | {m['mtype']} | {m['status']} | {_cell_list(m['deps'])} | {m['scope']} |"
        )
    lines += ["<!-- milestones:end -->", "<!-- matrix:start -->", "## Dependency matrix"]
    lines.append("| |" + "".join(f" {mid} |" for mid in ids))
    lines.append("|" + "---|" * (len(ids) + 1))
    for m in milestones:
        deps = set(m["deps"])
        lines.append(f"| {m['id']} |" + "".join(" x |" if target in deps else " . |" for target in ids))
    lines.append("<!-- matrix:end -->")
    for m in milestones:
        mid = m["id"]
        lines += [f"<!-- {mid}:start -->", f"## {mid} {m['title']}", "### WPs", WP_HEADER, WP_SEPARATOR]
        for w in wps.get(mid, []):
            lines.append(
                f"| WP{w['seq']} | {w['title']} | {w['kind']} | {w['depth']} | {_cell_list(w['deps'])} |"
                f" {w['scope']} | {w['calls']} | {w['status']} |"
            )
        lines.append(f"<!-- {mid}:end -->")
    return "\n".join(lines) + "\n"


def edge_roadmap() -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Synthetic legacy roadmap covering every enum value, dense dependencies, and escaped or unicode cells."""
    short_count = max(len(STATUSES), len(MILESTONE_TYPES))
    milestones: list[dict[str, Any]] = []
    for n in range(1, short_count + 1):
        milestones.append(
            {
                "id": f"M{n}",
                "title": "Pipe \\| and unicode café ✓" if n == 1 else f"Milestone {n} — ünïcode",
                "mtype": MILESTONE_TYPES[(n - 1) % len(MILESTONE_TYPES)],
                "status": STATUSES[(n - 1) % len(STATUSES)],
                "deps": [f"M{j}" for j in range(1, n)],
                "scope": "-" if n % 2 == 0 else f"docs/m{n}.md",
            }
        )
    short_ids = [m["id"] for m in milestones]
    milestones.append(
        {"id": LONG_ID, "title": "Long series", "mtype": MILESTONE_TYPES[0], "status": "planned", "deps": short_ids, "scope": ""}
    )

    wp_count = max(len(KINDS), len(DEPTHS), len(WP_STATUSES))
    wps: dict[str, list[dict[str, Any]]] = {}
    for k, m in enumerate(milestones):
        rows = []
        for i in range(1, wp_count + 1):
            deps = [f"WP{j}" for j in range(1, i)]
            if k > 0 and i == 1:
                deps.append("M1.WP1")
            rows.append(
                {
                    "seq": i,
                    "title": "Pipe \\| " + "x" * 53 if (k == 0 and i == 1) else f"WP {i} ✓ café",
                    "kind": KINDS[(i - 1) % len(KINDS)],
                    "depth": DEPTHS[(i - 1) % len(DEPTHS)],
                    "deps": deps,
                    "scope": "-" if i % 2 else "docs/ü/w.md",
                    "calls": ("-", "0", "12345")[i % 3],
                    "status": WP_STATUSES[(i - 1 + k) % len(WP_STATUSES)],
                }
            )
        wps[m["id"]] = rows
    return milestones, wps


def one_wp_text(title: str) -> str:
    milestones = [
        {"id": "M1", "title": "One", "mtype": "build", "status": "planned", "deps": [], "scope": "-"}
    ]
    wps = {
        "M1": [
            {"seq": 1, "title": title, "kind": "build", "depth": "surface", "deps": [], "scope": "-", "calls": "-",
             "status": "todo"}
        ]
    }
    return legacy_text(milestones, wps)


def build_edge_store(conn: sqlite3.Connection) -> None:
    """Fill a store through the store API with the same edge content, using every enum value and dense edges."""
    short_count = max(len(STATUSES), len(MILESTONE_TYPES))
    shorts: list[store.Milestone] = []
    for n in range(short_count):
        m = store.insert_milestone(
            conn,
            series="milestone_short",
            title=f"Edge {n + 1} | ü ✓",
            mtype=MILESTONE_TYPES[n % len(MILESTONE_TYPES)],
            status=STATUSES[n % len(STATUSES)],
            description=DESCRIPTIONS[n % len(DESCRIPTIONS)],
        )
        for prev in shorts:
            store.add_milestone_dependency(conn, m.id, prev.id)
        shorts.append(m)
    long_m = store.insert_milestone(
        conn, series="milestone_long", title="Edge long", mtype=MILESTONE_TYPES[0], status="planned", description=""
    )
    for prev in shorts:
        store.add_milestone_dependency(conn, long_m.id, prev.id)

    wp_count = max(len(KINDS), len(DEPTHS), len(WP_STATUSES))
    first_wp_id = ""
    for k, m in enumerate([*shorts, long_m]):
        wps: list[store.Wp] = []
        for i in range(wp_count):
            title = "A" * WP_TITLE_MAX if (k == 0 and i == 0) else f"WP {i + 1} ✓ café"
            wp = store.insert_wp(
                conn,
                m.id,
                title=title,
                kind=KINDS[i % len(KINDS)],
                depth=DEPTHS[i % len(DEPTHS)],
                scope=("", "-", "docs/ü.md")[i % 3],
                calls=(None, 0, 12345)[i % 3],
                status=WP_STATUSES[(i + k) % len(WP_STATUSES)],
            )
            for prev in wps:
                store.add_wp_dependency(conn, wp.id, prev.id)
            if k > 0 and i == 0:
                store.add_wp_dependency(conn, wp.id, first_wp_id)
            wps.append(wp)
        if k == 0:
            first_wp_id = wps[0].id
        for c, kind in enumerate(CAVEAT_KINDS):
            caveat = store.insert_caveat(conn, kind=kind, text=f"Caveat {c} ✓\nsecond line", milestone_id=m.id)
            if c % 2:
                store.update_caveat(conn, caveat.id, requested_state="resolved")
        store.insert_caveat(conn, kind=CAVEAT_KINDS[0], text="C" * CAVEAT_TEXT_MAX, wp_id=wps[-1].id)


def handcrafted_document() -> dict[str, Any]:
    """A canonical document written by hand, not exported from a store. Every enum value and edge case appears."""
    short_count = max(len(STATUSES), len(MILESTONE_TYPES))
    wp_count = max(len(KINDS), len(DEPTHS), len(WP_STATUSES))
    milestones = []
    for n in range(1, short_count + 1):
        mid = f"M{n}"
        wps = []
        for i in range(1, wp_count + 1):
            wps.append(
                {
                    "id": f"{mid}.WP{i}",
                    "seq": i,
                    "title": "H" * WP_TITLE_MAX if (n == 1 and i == 1) else f"Hand WP {i} ✓",
                    "kind": KINDS[(i - 1) % len(KINDS)],
                    "depth": DEPTHS[(i - 1) % len(DEPTHS)],
                    "scope": "" if i % 2 else "docs/ü/w.md",
                    "calls": None if i % 3 == 1 else i * 1000,
                    "status": WP_STATUSES[(i - 1 + n) % len(WP_STATUSES)],
                    "depends_on": [f"{mid}.WP{j}" for j in range(1, i)],
                    "caveats": [{"kind": CAVEAT_KINDS[0], "text": "Caveat | pipe\nline two", "state": "open"}]
                    if i == 1
                    else [],
                }
            )
        milestones.append(
            {
                "id": mid,
                "seq": n,
                "id_series": "milestone_short",
                "title": f"Hand milestone {n} ✓",
                "mtype": MILESTONE_TYPES[(n - 1) % len(MILESTONE_TYPES)],
                "status": STATUSES[(n - 1) % len(STATUSES)],
                "description": ("", "-", "Line one\nLine two")[n % 3],
                "next_wp_seq": wp_count + 1,
                "depends_on": [f"M{j}" for j in range(1, n)],
                "caveats": [
                    {"kind": CAVEAT_KINDS[(n - 1) % len(CAVEAT_KINDS)], "text": "Open ✓\nnote", "state": "open"},
                    {"kind": CAVEAT_KINDS[n % len(CAVEAT_KINDS)], "text": "R" * CAVEAT_TEXT_MAX, "state": "resolved"},
                ],
                "wps": wps,
            }
        )
    return {"format": interchange.FORMAT, "format_version": interchange.FORMAT_VERSION, "milestones": milestones}


def snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Logical state of a store. Revisions are left out because each import stamps one revision on every row."""
    milestones = store.list_milestones(conn)
    wps = [w for m in milestones for w in store.list_wps(conn, m.id)]
    caveats = [c for m in milestones for c in store.list_caveats(conn, milestone_id=m.id)]
    caveats += [c for w in wps for c in store.list_caveats(conn, wp_id=w.id)]
    return {
        "milestones": [
            (m.id, m.seq, m.id_series, m.title, m.mtype, m.status, m.description, m.next_wp_seq) for m in milestones
        ],
        "wps": [(w.id, w.milestone_id, w.seq, w.title, w.kind, w.depth, w.scope, w.calls, w.status) for w in wps],
        "milestone_deps": {m.id: store.list_milestone_dependencies(conn, m.id) for m in milestones},
        "wp_deps": {w.id: store.list_wp_dependencies(conn, w.id) for w in wps},
        "caveats": [(c.milestone_id, c.wp_id, c.kind, c.text, c.state) for c in caveats],
        "counters": conn.execute("SELECT series, next_value FROM id_counter ORDER BY series").fetchall(),
    }


def normalised(parsed: importer.LegacyRoadmap) -> tuple[Any, ...]:
    """Parser output reduced to the legacy fields that both sides of a round trip must agree on."""
    milestones = sorted((m.id, m.title, m.mtype, m.status, m.description) for m in parsed.milestones)
    wps = sorted((w.id, w.title, w.kind, w.depth, w.status, w.scope, w.calls) for w in parsed.wps)
    milestone_deps = sorted((k, tuple(sorted(v))) for k, v in parsed.milestone_depends_on.items())
    wp_deps = sorted((k, tuple(sorted(v))) for k, v in parsed.wp_depends_on.items())
    return milestones, wps, milestone_deps, wp_deps


def load_markdown(conn: sqlite3.Connection, text: str) -> None:
    importer.load_legacy_roadmap(conn, importer.parse_legacy_roadmap(text))


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        root = os.environ.get(SCRATCH_ENV)
        if root:
            Path(root).mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="roundtrip_fidelity_", dir=root or None)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def new_store(self, name: str) -> sqlite3.Connection:
        # Cleanups run last-in first-out, so each connection closes before the directory is removed.
        conn = store.connect(Path(self.tmp) / name)
        self.addCleanup(conn.close)
        store.migrate(conn)
        return conn


class MarkdownChainTests(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.milestones, self.wps = edge_roadmap()
        self.edge_md = legacy_text(self.milestones, self.wps)

    def test_edge_markdown_parses_to_declared_structure(self) -> None:
        parsed = importer.parse_legacy_roadmap(self.edge_md)
        self.assertEqual(len(parsed.milestones), len(self.milestones))
        self.assertEqual(len(parsed.wps), sum(len(rows) for rows in self.wps.values()))
        by_id = {w.id: w for w in parsed.wps}
        self.assertEqual(by_id["M1.WP1"].title, "Pipe | " + "x" * 53)
        self.assertEqual(len(by_id["M1.WP1"].title), WP_TITLE_MAX)
        self.assertEqual([by_id[f"M1.WP{i}"].calls for i in (1, 2, 3)], [0, 12345, None])
        self.assertEqual(parsed.milestones[0].title, "Pipe | and unicode café ✓")
        self.assertEqual(parsed.milestone_depends_on["M3"], ("M1", "M2"))
        self.assertEqual(parsed.wp_depends_on["M2.WP1"], ("M1.WP1",))

    def test_markdown_store_json_store_markdown_is_stable(self) -> None:
        a = self.new_store("md_a.db")
        load_markdown(a, self.edge_md)
        md_a = exporter.export_markdown(a)
        json_a = interchange.export_json(a)

        b = self.new_store("json_b.db")
        interchange.import_json(b, json_a)

        self.assertEqual(exporter.export_markdown(b), md_a)
        self.assertEqual(interchange.export_json(b), json_a)
        self.assertEqual(snapshot(b), snapshot(a))
        self.assertEqual(normalised(importer.parse_legacy_roadmap(md_a)), normalised(importer.parse_legacy_roadmap(self.edge_md)))

    def test_markdown_export_is_a_fixed_point_after_one_normalisation(self) -> None:
        a = self.new_store("md_a.db")
        load_markdown(a, self.edge_md)
        md_1 = exporter.export_markdown(a)

        b = self.new_store("md_b.db")
        load_markdown(b, md_1)
        self.assertEqual(exporter.export_markdown(b), md_1)
        self.assertEqual(snapshot(b), snapshot(a))

    def test_dependency_edges_match_declared_graph(self) -> None:
        a = self.new_store("md_a.db")
        load_markdown(a, self.edge_md)
        stored = snapshot(a)
        declared_ms = sum(len(m["deps"]) for m in self.milestones)
        declared_wp = sum(len(w["deps"]) for rows in self.wps.values() for w in rows)
        self.assertEqual(sum(len(v) for v in stored["milestone_deps"].values()), declared_ms)
        self.assertEqual(sum(len(v) for v in stored["wp_deps"].values()), declared_wp)

    def test_pipes_and_backslashes_survive_markdown_and_json(self) -> None:
        a = self.new_store("a.db")
        m = store.insert_milestone(
            a, series="milestone_short", title="Back\\|slash | pipe", mtype="build", description="docs\\|x"
        )
        store.insert_wp(a, m.id, title="Pipe | in WP", kind="build", depth="surface", scope="a\\b|c")

        b = self.new_store("md_b.db")
        load_markdown(b, exporter.export_markdown(a))
        c = self.new_store("json_c.db")
        interchange.import_json(c, interchange.export_json(a))

        for conn in (b, c):
            with self.subTest(conn=str(conn)):
                milestone = store.get_milestone(conn, "M1")
                wp = store.get_wp(conn, "M1.WP1")
                self.assertEqual((milestone.title, milestone.description), ("Back\\|slash | pipe", "docs\\|x"))
                self.assertEqual((wp.title, wp.scope), ("Pipe | in WP", "a\\b|c"))

    def test_sixty_character_wp_title_is_the_markdown_limit(self) -> None:
        parsed = importer.parse_legacy_roadmap(one_wp_text("x" * WP_TITLE_MAX))
        self.assertEqual(parsed.wps[0].title, "x" * WP_TITLE_MAX)
        with self.assertRaisesRegex(importer.LegacyParseError, "limit is 60"):
            importer.parse_legacy_roadmap(one_wp_text("x" * (WP_TITLE_MAX + 1)))

    def test_all_enum_values_survive_markdown(self) -> None:
        parsed = importer.parse_legacy_roadmap(self.edge_md)
        self.assertEqual({m.status for m in parsed.milestones}, set(STATUSES))
        self.assertEqual({m.mtype for m in parsed.milestones}, set(MILESTONE_TYPES))
        self.assertEqual({w.kind for w in parsed.wps}, set(KINDS))
        self.assertEqual({w.depth for w in parsed.wps}, set(DEPTHS))
        self.assertEqual({w.status for w in parsed.wps}, set(WP_STATUSES))

        a = self.new_store("md_a.db")
        load_markdown(a, self.edge_md)
        self.assertEqual({m.status for m in store.list_milestones(a)}, set(STATUSES))
        self.assertEqual({w.kind for m in store.list_milestones(a) for w in store.list_wps(a, m.id)}, set(KINDS))

    def test_imported_counters_allocate_past_markdown_ids(self) -> None:
        a = self.new_store("md_a.db")
        load_markdown(a, self.edge_md)
        short_count = len([m for m in self.milestones if m["id"] != LONG_ID])

        new_short = store.insert_milestone(a, series="milestone_short", title="Next", mtype="build")
        self.assertEqual(new_short.id, f"M{short_count + 1}")
        new_long = store.insert_milestone(a, series="milestone_long", title="Next long", mtype="build")
        self.assertEqual(new_long.id, f"M{engine.LONG_SERIES_FIRST + 1}")
        new_wp = store.insert_wp(a, "M1", title="Next WP", kind="build", depth="surface")
        self.assertEqual(new_wp.seq, len(self.wps["M1"]) + 1)


class JsonChainTests(_StoreCase):
    def test_store_json_import_export_is_byte_identical(self) -> None:
        a = self.new_store("a.db")
        build_edge_store(a)
        text = interchange.export_json(a)

        b = self.new_store("b.db")
        interchange.import_json(b, text)
        self.assertEqual(interchange.export_json(b), text)
        self.assertEqual(snapshot(b), snapshot(a))

    def test_export_is_canonical_form(self) -> None:
        a = self.new_store("a.db")
        build_edge_store(a)
        text = interchange.export_json(a)
        self.assertEqual(text, canonical_text(json.loads(text)))
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"))

    def test_handcrafted_document_round_trips_byte_identical(self) -> None:
        text = canonical_text(handcrafted_document())
        b = self.new_store("b.db")
        interchange.import_json(b, text)
        self.assertEqual(interchange.export_json(b), text)

        c = self.new_store("c.db")
        interchange.import_json(c, interchange.export_json(b))
        self.assertEqual(snapshot(c), snapshot(b))

    def test_json_rejects_wp_title_over_limit_without_writing(self) -> None:
        doc = handcrafted_document()
        doc["milestones"][0]["wps"][0]["title"] = "t" * (WP_TITLE_MAX + 1)
        conn = self.new_store("j.db")
        with self.assertRaisesRegex(interchange.InterchangeError, "must be 1 to 60 characters"):
            interchange.import_json(conn, canonical_text(doc))
        self.assertEqual(store.list_milestones(conn), [])

    def test_json_rejects_caveat_text_over_limit(self) -> None:
        doc = handcrafted_document()
        doc["milestones"][0]["caveats"][0]["text"] = "c" * (CAVEAT_TEXT_MAX + 1)
        conn = self.new_store("j.db")
        with self.assertRaisesRegex(interchange.InterchangeError, "must be 1 to 500 characters"):
            interchange.import_json(conn, canonical_text(doc))
        self.assertEqual(store.list_milestones(conn), [])

    def test_imported_counters_allocate_past_json_ids(self) -> None:
        a = self.new_store("a.db")
        build_edge_store(a)
        c = self.new_store("c.db")
        interchange.import_json(c, interchange.export_json(a))

        short_count = max(len(STATUSES), len(MILESTONE_TYPES))
        new_short = store.insert_milestone(c, series="milestone_short", title="Next", mtype="build")
        self.assertEqual(new_short.id, f"M{short_count + 1}")
        new_long = store.insert_milestone(c, series="milestone_long", title="Next long", mtype="build")
        self.assertEqual(new_long.id, f"M{engine.LONG_SERIES_FIRST + 1}")


class DocumentedLossTests(_StoreCase):
    """Known lossy steps. Each assertion records the current behaviour so a change to it is visible."""

    def test_newline_in_title_is_flattened_by_markdown_only(self) -> None:
        a = self.new_store("a.db")
        m = store.insert_milestone(a, series="milestone_short", title="Line one\nLine two", mtype="build")
        md = exporter.export_markdown(a)

        b = self.new_store("b.db")
        load_markdown(b, md)
        self.assertEqual(store.get_milestone(b, m.id).title, "Line one Line two")
        self.assertEqual(json.loads(interchange.export_json(a))["milestones"][0]["title"], "Line one\nLine two")

    def test_dash_description_reads_back_empty_from_markdown(self) -> None:
        a = self.new_store("a.db")
        store.insert_milestone(a, series="milestone_short", title="Dash", mtype="build", description="-")
        b = self.new_store("b.db")
        load_markdown(b, exporter.export_markdown(a))
        self.assertEqual(store.get_milestone(b, "M1").description, "")

        c = self.new_store("c.db")
        interchange.import_json(c, interchange.export_json(a))
        self.assertEqual(store.get_milestone(c, "M1").description, "-")

    def test_padded_title_is_trimmed_by_markdown_only(self) -> None:
        a = self.new_store("a.db")
        store.insert_milestone(a, series="milestone_short", title="  padded  ", mtype="build")
        b = self.new_store("b.db")
        load_markdown(b, exporter.export_markdown(a))
        self.assertEqual(store.get_milestone(b, "M1").title, "padded")

        c = self.new_store("c.db")
        interchange.import_json(c, interchange.export_json(a))
        self.assertEqual(store.get_milestone(c, "M1").title, "  padded  ")

    def test_caveats_are_dropped_by_markdown_only(self) -> None:
        a = self.new_store("a.db")
        m = store.insert_milestone(a, series="milestone_short", title="Caveated", mtype="build")
        w = store.insert_wp(a, m.id, title="Caveated WP", kind="build", depth="surface")
        store.insert_caveat(a, kind="risk", text="Open risk", milestone_id=m.id)
        store.insert_caveat(a, kind="note", text="Open note", wp_id=w.id)
        self.assertEqual(len(json.loads(interchange.export_json(a))["milestones"][0]["caveats"]), 1)

        b = self.new_store("b.db")
        load_markdown(b, exporter.export_markdown(a))
        self.assertEqual(store.list_caveats(b, milestone_id=m.id), [])
        self.assertEqual(store.list_caveats(b, wp_id=w.id), [])

    def test_empty_store_has_no_markdown_form(self) -> None:
        a = self.new_store("a.db")
        with self.assertRaisesRegex(importer.LegacyParseError, "no milestone rows"):
            importer.parse_legacy_roadmap(exporter.export_markdown(a))

        empty = canonical_text(
            {"format": interchange.FORMAT, "format_version": interchange.FORMAT_VERSION, "milestones": []}
        )
        self.assertEqual(interchange.export_json(a), empty)
        b = self.new_store("b.db")
        interchange.import_json(b, empty)
        self.assertEqual(snapshot(b), snapshot(a))


class LiveRoadmapTests(_StoreCase):
    """Checks on the repository ROADMAP.md. Every expected value comes from the parser, so edits to the file do not break them."""

    def setUp(self) -> None:
        super().setUp()
        self.parsed = importer.read_legacy_roadmap(repo_roadmap_md())
        self.conn = self.new_store("live.db")
        importer.load_legacy_roadmap(self.conn, self.parsed)

    def test_store_counts_and_counters_match_parser(self) -> None:
        milestones = store.list_milestones(self.conn)
        wps = [w for m in milestones for w in store.list_wps(self.conn, m.id)]
        self.assertEqual(len(milestones), len(self.parsed.milestones))
        self.assertEqual(len(wps), len(self.parsed.wps))
        self.assertEqual(
            sum(len(store.list_milestone_dependencies(self.conn, m.id)) for m in milestones),
            sum(len(v) for v in self.parsed.milestone_depends_on.values()),
        )
        self.assertEqual(
            sum(len(store.list_wp_dependencies(self.conn, w.id)) for w in wps),
            sum(len(v) for v in self.parsed.wp_depends_on.values()),
        )
        counters = dict(self.conn.execute("SELECT series, next_value FROM id_counter").fetchall())
        for series, next_value in self.parsed.next_values.items():
            with self.subTest(series=series):
                self.assertEqual(counters[series], next_value)

    def test_markdown_export_reparses_to_parsed_content(self) -> None:
        exported = exporter.export_markdown(self.conn)
        self.assertEqual(normalised(importer.parse_legacy_roadmap(exported)), normalised(self.parsed))

    def test_markdown_export_is_a_fixed_point(self) -> None:
        md_1 = exporter.export_markdown(self.conn)
        again = self.new_store("again.db")
        load_markdown(again, md_1)
        self.assertEqual(exporter.export_markdown(again), md_1)

    def test_json_round_trip_is_byte_identical(self) -> None:
        text = interchange.export_json(self.conn)
        b = self.new_store("json_b.db")
        interchange.import_json(b, text)
        self.assertEqual(interchange.export_json(b), text)
        self.assertEqual(snapshot(b), snapshot(self.conn))


if __name__ == "__main__":
    unittest.main()
