"""Legacy ROADMAP.md parser (M5, WP1): milestone list, dependency matrix, WP tables, and ID counters.

Standard library only. This module is pure: it turns the text of the legacy root ROADMAP.md into the store's domain
dataclasses (Milestone, Wp), dependency adjacency, and the next value of each milestone ID series. It opens no
connection and writes nothing. Loading the result through the engine validator into the store is M5 WP2. Dependency
cycles are not checked here; the engine DAG validator owns that rule.

Table columns are read by header name, so a reordered or renamed column fails loudly instead of shifting values.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

# store.py and engine.py sit beside this module and are not a package; same import pattern as engine.py.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from engine import (  # noqa: E402
    LONG_SERIES_FIRST,
    SHORT_SERIES_MAX,
    check_edge_endpoints,
    milestone_id_for,
    topological_order,
)
from store import (  # noqa: E402
    IdSeries,
    Milestone,
    MilestoneStatus,
    MilestoneType,
    StoreError,
    Wp,
    WpDepth,
    WpKind,
    WpStatus,
    Writes,
    migrate,
    transaction,
)

# Legacy header "title<=60"; the schema CHECK enforces the same limit on wp.title.
WP_TITLE_MAX = 60

_MILESTONE_HEADERS = ("id", "title", "mtype", "status", "depends_on", "scope")
_WP_HEADERS = ("WP", "title<=60", "kind", "depth", "deps", "scope", "calls", "status")
_MILESTONE_TYPES = get_args(MilestoneType)
_MILESTONE_STATUSES = get_args(MilestoneStatus)
_WP_KINDS = get_args(WpKind)
_WP_DEPTHS = get_args(WpDepth)
_WP_STATUSES = get_args(WpStatus)

_MS_ID = re.compile(r"M[1-9]\d*")
_WP_LOCAL = re.compile(r"WP([1-9]\d*)")
_WP_FULL = re.compile(r"(M[1-9]\d*)\.WP([1-9]\d*)")
_SEPARATOR_CELL = re.compile(r":?-+:?")
_CALLS = re.compile(r"\d+")
_SECTION = re.compile(r"<!-- (M[1-9]\d*):start -->(.*?)<!-- \1:end -->", re.DOTALL)


class LegacyParseError(ValueError):
    """The legacy ROADMAP.md is malformed. The message names the milestone, WP, or table that failed.

    Raised instead of repairing the file silently, so a bad import never reaches the store.
    """


@dataclass(frozen=True)
class LegacyRoadmap:
    """The parsed legacy roadmap, in file order, ready for engine validation and store load (WP2).

    milestones: each Milestone carries next_wp_seq, the counter for its WPs. updated_revision is 0 here; the store
    stamps the real revision when the rows are written.
    wps: every WP, milestone by milestone, in table order.
    milestone_depends_on and wp_depends_on: adjacency over every ID, with an empty tuple for no dependencies, so
    the engine sees a complete graph. Cross-milestone WP edges are kept.
    next_values: id_counter.next_value per milestone series. It is one above the highest imported number, so
    existing M1.. and M1000+ IDs are never reissued.
    """

    milestones: tuple[Milestone, ...]
    wps: tuple[Wp, ...]
    milestone_depends_on: Mapping[str, tuple[str, ...]]
    wp_depends_on: Mapping[str, tuple[str, ...]]
    next_values: Mapping[IdSeries, int]


def read_legacy_roadmap(path: str | Path) -> LegacyRoadmap:
    """Read the legacy ROADMAP.md at path as UTF-8 and parse it. OSError propagates unchanged."""
    return parse_legacy_roadmap(Path(path).read_text(encoding="utf-8"))


def parse_legacy_roadmap(text: str) -> LegacyRoadmap:
    """Parse the full text of a legacy ROADMAP.md into engine domain rows.

    Raises LegacyParseError for a missing or duplicate region, section, or milestone; a malformed table; a bad
    enum, title, or calls value; an unknown dependency target; or a dependency matrix that disagrees with the
    depends_on column.
    """
    ms_rows = _table_rows(_single_region(text, "milestones"), _MILESTONE_HEADERS, "milestones")
    if not ms_rows:
        raise LegacyParseError("milestones region has no milestone rows")
    ms_ids = [_ms_id(row["id"], "milestone list") for row in ms_rows]
    if len(set(ms_ids)) != len(ms_ids):
        raise LegacyParseError(f"duplicate milestone id in milestone list: {ms_ids}")
    known_ms = set(ms_ids)

    sections = _milestone_sections(text)
    orphans = sorted(set(sections) - known_ms)
    if orphans:
        raise LegacyParseError(f"WP sections {orphans} have no milestone in the milestone list {sorted(known_ms)}")

    wps: list[Wp] = []
    wp_raw: dict[str, list[str]] = {}
    next_wp_seq: dict[str, int] = {}
    for ms_id in ms_ids:
        seen: set[int] = set()
        # A planned milestone may have no WP section yet; it then has no WPs and its next WP seq is 1.
        section = sections.get(ms_id)
        rows = [] if section is None else _table_rows(section, _WP_HEADERS, f"{ms_id} WPs")
        for row in rows:
            local = _WP_LOCAL.fullmatch(row["WP"])
            if local is None:
                raise LegacyParseError(f"{ms_id}: WP id {row['WP']!r} is not WP<n>")
            seq = int(local.group(1))
            if seq in seen:
                raise LegacyParseError(f"{ms_id}: duplicate WP{seq}")
            seen.add(seq)
            wp_id = f"{ms_id}.WP{seq}"
            wps.append(
                Wp(
                    id=wp_id,
                    milestone_id=ms_id,
                    seq=seq,
                    title=_wp_title(row["title<=60"], wp_id),
                    kind=_choice(row["kind"], _WP_KINDS, f"{wp_id} kind"),
                    depth=_choice(row["depth"], _WP_DEPTHS, f"{wp_id} depth"),
                    scope=_dash_empty(row["scope"]),
                    calls=_calls(row["calls"], wp_id),
                    status=_choice(row["status"], _WP_STATUSES, f"{wp_id} status"),
                    updated_revision=0,
                )
            )
            wp_raw[wp_id] = _split_list(row["deps"])
        next_wp_seq[ms_id] = max(seen, default=0) + 1

    known_wp = {w.id for w in wps}
    wp_depends_on = {
        w.id: _dedupe(_wp_dep(token, w.milestone_id, w.id, known_wp) for token in wp_raw[w.id]) for w in wps
    }

    milestones: list[Milestone] = []
    ms_depends_on: dict[str, tuple[str, ...]] = {}
    for row in ms_rows:
        ms_id = _ms_id(row["id"], "milestone list")
        seq = int(ms_id[1:])
        series: IdSeries = "milestone_short" if seq <= SHORT_SERIES_MAX else "milestone_long"
        ms_depends_on[ms_id] = _dedupe(
            _known(token, known_ms, f"{ms_id} depends_on") for token in _split_list(row["depends_on"])
        )
        milestones.append(
            Milestone(
                id=ms_id,
                seq=seq,
                id_series=series,
                title=_nonempty(row["title"], f"{ms_id} title"),
                mtype=_choice(row["mtype"], _MILESTONE_TYPES, f"{ms_id} mtype"),
                status=_choice(row["status"], _MILESTONE_STATUSES, f"{ms_id} status"),
                description=_dash_empty(row["scope"]),
                next_wp_seq=next_wp_seq[ms_id],
                updated_revision=0,
            )
        )

    _check_matrix(text, ms_depends_on)

    short_max = max((m.seq for m in milestones if m.id_series == "milestone_short"), default=0)
    long_max = max((m.seq for m in milestones if m.id_series == "milestone_long"), default=LONG_SERIES_FIRST - 1)
    return LegacyRoadmap(
        milestones=tuple(milestones),
        wps=tuple(wps),
        milestone_depends_on=ms_depends_on,
        wp_depends_on=wp_depends_on,
        next_values={"milestone_short": short_max + 1, "milestone_long": long_max + 1},
    )


def _single_region(text: str, name: str) -> str:
    pattern = re.compile(rf"<!-- {re.escape(name)}:start -->(.*?)<!-- {re.escape(name)}:end -->", re.DOTALL)
    found = pattern.findall(text)
    if len(found) != 1:
        raise LegacyParseError(f"expected one {name} region, found {len(found)}")
    return found[0]


def _milestone_sections(text: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    for match in _SECTION.finditer(text):
        ms_id = match.group(1)
        if ms_id in sections:
            raise LegacyParseError(f"duplicate section for {ms_id}")
        sections[ms_id] = match.group(2)
    return sections


def _parse_table(text: str, where: str) -> tuple[list[str], list[list[str]]]:
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("|")]
    if len(lines) < 2:
        raise LegacyParseError(f"{where}: table header or separator missing")
    header = _cells(lines[0], where)
    separator = _cells(lines[1], where)
    if len(separator) != len(header) or not all(_SEPARATOR_CELL.fullmatch(cell) for cell in separator):
        raise LegacyParseError(f"{where}: second table line is not a separator row")
    rows: list[list[str]] = []
    for line in lines[2:]:
        cells = _cells(line, where)
        if len(cells) != len(header):
            raise LegacyParseError(f"{where}: row has {len(cells)} cells, header has {len(header)}: {line}")
        rows.append(cells)
    return header, rows


def _table_rows(text: str, headers: tuple[str, ...], where: str) -> list[dict[str, str]]:
    header, rows = _parse_table(text, where)
    if tuple(header) != headers:
        raise LegacyParseError(f"{where}: header {header} does not match expected {list(headers)}")
    return [dict(zip(headers, cells)) for cells in rows]


def _cells(line: str, where: str) -> list[str]:
    # The exporter writes a literal pipe inside a cell as "\|"; only an unescaped "|" separates cells.
    if len(line) < 2 or not line.endswith("|"):
        raise LegacyParseError(f"{where}: malformed table line {line!r}")
    body = line[1:-1]
    cells: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body) and body[i + 1] == "|":
            current.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    cells.append("".join(current).strip())
    return cells


def _check_matrix(text: str, depends_on: Mapping[str, tuple[str, ...]]) -> None:
    # Row M5, column M3 marked "x" means M5 depends on M3, the same direction as depends_on.
    header, rows = _parse_table(_single_region(text, "matrix"), "matrix")
    if header[0] != "" or sorted(header[1:]) != sorted(depends_on):
        raise LegacyParseError(f"matrix columns {header[1:]} do not match the milestone list")
    if sorted(row[0] for row in rows) != sorted(depends_on):
        raise LegacyParseError("matrix rows do not match the milestone list")
    for row in rows:
        label = row[0]
        bad = sorted({cell for cell in row[1:] if cell not in ("x", ".")})
        if bad:
            raise LegacyParseError(f"matrix row {label} has cells {bad}; expected 'x' or '.'")
        marked = {col for col, cell in zip(header[1:], row[1:]) if cell == "x"}
        if marked != set(depends_on[label]):
            raise LegacyParseError(
                f"matrix row {label} marks {sorted(marked)} but depends_on is {list(depends_on[label])}"
            )


def _ms_id(value: str, where: str) -> str:
    if _MS_ID.fullmatch(value) is None:
        raise LegacyParseError(f"{where}: {value!r} is not a milestone id M<n>")
    return value


def _known(token: str, known: set[str], where: str) -> str:
    if _MS_ID.fullmatch(token) is None or token not in known:
        raise LegacyParseError(f"{where}: unknown milestone dependency {token!r}")
    return token


def _wp_dep(token: str, ms_id: str, wp_id: str, known_wp: set[str]) -> str:
    # A bare WP<n> names a WP in the same milestone; M<n>.WP<n> names one anywhere.
    local = _WP_LOCAL.fullmatch(token)
    full = _WP_FULL.fullmatch(token)
    if local is not None:
        target = f"{ms_id}.WP{local.group(1)}"
    elif full is not None:
        target = token
    else:
        raise LegacyParseError(f"{wp_id}: dependency {token!r} is not WP<n> or M<n>.WP<n>")
    if target not in known_wp:
        raise LegacyParseError(f"{wp_id}: unknown WP dependency {target!r}")
    return target


def _split_list(cell: str) -> list[str]:
    if cell == "-" or cell == "":
        return []
    return [token.strip() for token in cell.split(",") if token.strip()]


def _dedupe(tokens: Iterable[str]) -> tuple[str, ...]:
    # Repeated dependency tokens collapse to one edge; order of first appearance is kept.
    return tuple(dict.fromkeys(tokens))


def _dash_empty(cell: str) -> str:
    return "" if cell == "-" else cell


def _nonempty(value: str, where: str) -> str:
    if not value:
        raise LegacyParseError(f"{where} is empty")
    return value


def _wp_title(value: str, wp_id: str) -> str:
    title = _nonempty(value, f"{wp_id} title")
    if len(title) > WP_TITLE_MAX:
        raise LegacyParseError(f"{wp_id} title is {len(title)} characters; the limit is {WP_TITLE_MAX}")
    return title


def _choice(value: str, allowed: tuple[str, ...], where: str) -> str:
    if value not in allowed:
        raise LegacyParseError(f"{where}: {value!r} is not one of {', '.join(allowed)}")
    return value


def _calls(cell: str, wp_id: str) -> int | None:
    if cell == "-":
        return None
    if _CALLS.fullmatch(cell) is None:
        raise LegacyParseError(f"{wp_id}: calls {cell!r} is not a non-negative integer or '-'")
    return int(cell)


def load_legacy_roadmap(conn: sqlite3.Connection, roadmap: LegacyRoadmap) -> int:
    """Load a parsed legacy roadmap into the store in one write transaction and return the committed revision.

    The graph is validated by the engine before anything is written: every dependency endpoint must be a known
    ID, and neither the milestone graph nor the WP graph may contain a cycle. Milestone IDs and WP seqs are
    written exactly as they appear in the file. Each ID counter is raised to the imported next value but never
    lowered, so an ID the store already issued is never reissued.

    Every row shares one revision, bumped once. Any failure rolls the whole load back and propagates: StoreError
    for a graph violation or a storage failure (for example an ID already present in the store, or
    database_busy), and ValueError for an internally inconsistent LegacyRoadmap. Nothing is written in those cases.
    """
    _validate_roadmap(roadmap)
    migrate(conn)
    with transaction(conn, "write") as tx:
        writes = Writes(tx)
        revision = writes.revision()
        _insert_milestones(tx, roadmap.milestones, revision)
        _insert_wps(tx, roadmap.wps, revision)
        _insert_edges(
            tx,
            "INSERT INTO milestone_dependency (milestone_id, depends_on_id) VALUES (?, ?)",
            roadmap.milestone_depends_on,
        )
        _insert_edges(
            tx,
            "INSERT INTO wp_dependency (wp_id, depends_on_id) VALUES (?, ?)",
            roadmap.wp_depends_on,
        )
        _raise_counters(tx, roadmap.next_values)
        return revision


def _validate_roadmap(roadmap: LegacyRoadmap) -> None:
    # Runs before any write. Engine checks reject unknown endpoints and cycles; the rest guard against a
    # LegacyRoadmap that parse_legacy_roadmap could not have produced.
    ms_ids = {m.id for m in roadmap.milestones}
    wp_ids = {w.id for w in roadmap.wps}
    if len(ms_ids) != len(roadmap.milestones):
        raise ValueError("legacy roadmap repeats a milestone ID")
    if len(wp_ids) != len(roadmap.wps):
        raise ValueError("legacy roadmap repeats a WP ID")
    for m in roadmap.milestones:
        if milestone_id_for(m.id_series, m.seq) != m.id:
            raise ValueError(f"milestone {m.id} does not match its {m.id_series} series seq {m.seq}")
        next_value = roadmap.next_values[m.id_series]
        if m.seq >= next_value:
            raise ValueError(f"milestone {m.id} is at or above the {m.id_series} next value {next_value}")
    for w in roadmap.wps:
        if w.milestone_id not in ms_ids:
            raise ValueError(f"WP {w.id} belongs to unknown milestone {w.milestone_id}")

    _check_edge_map(roadmap.milestone_depends_on, ms_ids, "milestone")
    _check_edge_map(roadmap.wp_depends_on, wp_ids, "wp")
    # topological_order raises dependency_cycle for any cycle, including a self-edge.
    topological_order(roadmap.milestone_depends_on, edge_kind="milestone")
    topological_order(roadmap.wp_depends_on, edge_kind="wp")


def _check_edge_map(adjacency: Mapping[str, tuple[str, ...]], known: set[str], entity: str) -> None:
    for source, targets in adjacency.items():
        for target in targets:
            check_edge_endpoints((source, target), entity=entity, known_ids=known)


def _insert_milestones(tx: sqlite3.Connection, milestones: tuple[Milestone, ...], revision: int) -> None:
    for m in milestones:
        tx.execute(
            "INSERT INTO milestone (id, seq, id_series, title, mtype, status, description, next_wp_seq,"
            " updated_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (m.id, m.seq, m.id_series, m.title, m.mtype, m.status, m.description, m.next_wp_seq, revision),
        )


def _insert_wps(tx: sqlite3.Connection, wps: tuple[Wp, ...], revision: int) -> None:
    for w in wps:
        tx.execute(
            "INSERT INTO wp (id, milestone_id, seq, title, kind, depth, scope, calls, status, updated_revision)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (w.id, w.milestone_id, w.seq, w.title, w.kind, w.depth, w.scope, w.calls, w.status, revision),
        )


def _insert_edges(tx: sqlite3.Connection, sql: str, adjacency: Mapping[str, tuple[str, ...]]) -> None:
    for source, targets in adjacency.items():
        for target in targets:
            tx.execute(sql, (source, target))


def _raise_counters(tx: sqlite3.Connection, next_values: Mapping[IdSeries, int]) -> None:
    # Counters only move up: a store that already issued a higher value keeps it.
    current = dict(tx.execute("SELECT series, next_value FROM id_counter").fetchall())
    for series, imported in next_values.items():
        if series not in current:
            raise StoreError(
                "storage_error",
                f"id series {series!r} is missing",
                retryable=False,
                details={"series": series, "sqlite_code": None},
            )
        target = max(current[series], imported)
        if target != current[series]:
            tx.execute("UPDATE id_counter SET next_value = ? WHERE series = ?", (target, series))
