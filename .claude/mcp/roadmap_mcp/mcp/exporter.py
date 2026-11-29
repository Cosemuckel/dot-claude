"""Markdown exporter for the legacy root ROADMAP.md layout (M5, WP4).

Standard library only. Renders store state in the legacy layout: the milestone table, the dependency matrix, and one
WP table per milestone, each block wrapped in the HTML-comment markers the importer reads. The exporter owns no
roadmap rules and writes no files. It reads through store, builds the L3 projection through engine, and returns text
for the caller (cli.py) to write.

The legacy layout has no slot for caveats, so caveats are not rendered here; the canonical JSON interchange
(interchange.py) is the lossless export. A WP dependency on a WP of the same milestone uses the legacy short form
(WP3); one on another milestone uses the full ID (M2.WP3).
"""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# store.py and engine.py sit beside this module and are not a package, so the directory is put on sys.path first.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import engine  # noqa: E402
import store  # noqa: E402

_MILESTONE_HEADER = "| id | title | mtype | status | depends_on | scope |"
_MILESTONE_SEPARATOR = "|---|---|---|---|---|---|"
_WP_HEADER = "| WP | title<=60 | kind | depth | deps | scope | calls | status |"
_WP_SEPARATOR = "|---|---|---|---|---|---|---|---|"
_EMPTY = "-"
_LEVELS_WITH_WPS = ("L2", "L3")


def load_l3_projection(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return the L3 projection of the whole store, read from one snapshot.

    A deferred BEGIN opens a WAL read snapshot without taking the write lock, so milestones, WPs, edges, and caveats
    all come from the same revision even while another process writes. The snapshot is released on every path.
    """
    try:
        conn.execute("BEGIN")
        try:
            revision = store.get_revision(conn)
            milestones = store.list_milestones(conn)
            wps = [wp for m in milestones for wp in store.list_wps(conn, m.id)]
            # list_caveats takes exactly one owner, so every milestone and every WP is queried once.
            caveats = [c for m in milestones for c in store.list_caveats(conn, milestone_id=m.id)]
            caveats += [c for w in wps for c in store.list_caveats(conn, wp_id=w.id)]
            milestone_depends_on = {m.id: store.list_milestone_dependencies(conn, m.id) for m in milestones}
            wp_depends_on = {w.id: store.list_wp_dependencies(conn, w.id) for w in wps}
        finally:
            conn.rollback()
    except sqlite3.Error as exc:
        raise store.map_error(exc, "read") from exc
    return engine.build_projection(
        "L3",
        revision=revision,
        milestones=milestones,
        wps=wps,
        caveats=caveats,
        milestone_depends_on=milestone_depends_on,
        wp_depends_on=wp_depends_on,
    )


def export_markdown(conn: sqlite3.Connection) -> str:
    """Return the legacy ROADMAP.md text for the whole store."""
    return render_markdown(load_l3_projection(conn))


def render_markdown(projection: Mapping[str, Any]) -> str:
    """Render an L2 or L3 projection as legacy ROADMAP.md text.

    The projection is the output of engine.build_projection: milestones in seq order, each with its nested WPs.
    Raises ValueError for any other level, because L0 and L1 carry no scope, dependency, or nested WP fields.
    """
    level = projection.get("level")
    if level not in _LEVELS_WITH_WPS:
        raise ValueError(f"markdown export needs an L2 or L3 projection, got {level!r}")

    milestones: list[Mapping[str, Any]] = list(projection["milestones"])
    ids = [m["id"] for m in milestones]

    lines = ["# Roadmap", "<!-- milestones:start -->", _MILESTONE_HEADER, _MILESTONE_SEPARATOR]
    for m in milestones:
        lines.append(
            _table_row(
                m["id"],
                m["title"],
                m["mtype"],
                m["status"],
                _ids_cell(m["depends_on"]),
                m["description"],
            )
        )
    lines += ["<!-- milestones:end -->", "<!-- matrix:start -->", "## Dependency matrix"]
    lines += _matrix_lines(milestones, ids)
    lines.append("<!-- matrix:end -->")

    for m in milestones:
        lines += _milestone_block(m)

    return "\n".join(lines) + "\n"


def _matrix_lines(milestones: list[Mapping[str, Any]], ids: list[str]) -> list[str]:
    # A cell is "x" when the row milestone depends on the column milestone, "." otherwise, as in the legacy file.
    header = "| |" + "".join(f" {mid} |" for mid in ids)
    separator = "|" + "---|" * (len(ids) + 1)
    rows = []
    for source in milestones:
        deps = set(source["depends_on"])
        cells = "".join(" x |" if target in deps else " . |" for target in ids)
        rows.append(f"| {source['id']} |" + cells)
    return [header, separator, *rows]


def _milestone_block(m: Mapping[str, Any]) -> list[str]:
    milestone_id = m["id"]
    lines = [
        f"<!-- {milestone_id}:start -->",
        f"## {milestone_id} {_flat(m['title'])}",
        "### WPs",
        _WP_HEADER,
        _WP_SEPARATOR,
    ]
    for wp in m["wps"]:
        lines.append(
            _table_row(
                _short_wp_id(wp["id"], milestone_id),
                wp["title"],
                wp["kind"],
                wp["depth"],
                _wp_deps_cell(wp["depends_on"], milestone_id),
                wp["scope"],
                _EMPTY if wp["calls"] is None else str(wp["calls"]),
                wp["status"],
            )
        )
    lines.append(f"<!-- {milestone_id}:end -->")
    return lines


def _short_wp_id(wp_id: str, milestone_id: str) -> str:
    prefix = f"{milestone_id}."
    return wp_id[len(prefix) :] if wp_id.startswith(prefix) else wp_id


def _wp_deps_cell(depends_on: Iterable[str], milestone_id: str) -> str:
    return _ids_cell(_short_wp_id(dep, milestone_id) for dep in depends_on)


def _ids_cell(ids: Iterable[str]) -> str:
    joined = ",".join(ids)
    return joined if joined else _EMPTY


def _table_row(*cells: object) -> str:
    return "| " + " | ".join(_cell(c) for c in cells) + " |"


def _cell(value: object) -> str:
    # A table cell is one line, and a literal pipe would open a new column, so both are neutralised.
    return _flat(str(value)).replace("|", "\\|")


def _flat(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
