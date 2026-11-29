"""Canonical JSON export and import of the whole roadmap (M5, WP3).

Standard library only. Sits above store (primitives) and engine (DAG checks and ID rules). It never opens a
connection itself: the caller passes an open connection, so tests and the CLI choose the database.

Document shape (format_version 1):

    {"format": "roadmap-mcp-interchange", "format_version": 1,
     "milestones": [
       {"id", "seq", "id_series", "title", "mtype", "status", "description", "next_wp_seq",
        "depends_on": [milestone IDs], "caveats": [caveat],
        "wps": [{"id", "seq", "title", "kind", "depth", "scope", "calls", "status",
                 "depends_on": [WP IDs], "caveats": [caveat]}]}]}

    caveat = {"kind", "text", "state"}

Canonical form: UTF-8 text, two-space indent, object keys sorted, LF line endings, one trailing newline. The
document carries no revisions, caveat row IDs, or timestamps, so the same roadmap always exports to the same
bytes, and export_json(conn) after import_json(conn, text) reproduces text. Caveats keep their creation order
within their owner: import inserts them in document order, and the store lists them by id.

Import rules (import_json):
- The target must hold no milestones. Import never merges, so no ID can collide. Otherwise InterchangeError.
- IDs come from the document, not from the counters. A milestone ID must equal its series and seq
  (engine.milestone_id_for). Each series counter is then set to one above its highest imported seq, or to its
  seed when the series is empty, so no imported value is reused.
- Dependency endpoints and cycles are checked with the engine before any row is written. The engine raises
  StoreError codes unknown_id and dependency_cycle.
- Completion gates are not re-run: the document records settled state. Values are checked against the closed
  sets and length limits of docs/roadmap-mcp-schema.md.
- The whole import is one BEGIN IMMEDIATE transaction. Any failure writes nothing.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, get_args

# store.py and engine.py sit beside this module and are not a package; the same path setup as engine.py.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from engine import LONG_SERIES_FIRST, check_edge_endpoints, milestone_id_for, topological_order  # noqa: E402
from store import (  # noqa: E402
    CaveatKind,
    CaveatState,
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
    add_milestone_dependency_in_tx,
    add_wp_dependency_in_tx,
    get_revision,
    insert_caveat_in_tx,
    list_caveats,
    list_milestone_dependencies,
    list_milestones,
    list_wp_dependencies,
    list_wps,
    map_error,
    transaction,
    update_caveat_in_tx,
)

FORMAT = "roadmap-mcp-interchange"
FORMAT_VERSION = 1

# Schema limits (docs/roadmap-mcp-schema.md, table `wp` and table `caveat`).
WP_TITLE_MAX = 60
CAVEAT_TEXT_MAX = 500

# Seed value of each id_counter row before any milestone exists (schema.sql seeds).
_SERIES_SEED: dict[str, int] = {"milestone_short": 1, "milestone_long": LONG_SERIES_FIRST}

_ID_SERIES: tuple[str, ...] = get_args(IdSeries)
_MILESTONE_TYPES: tuple[str, ...] = get_args(MilestoneType)
_MILESTONE_STATUSES: tuple[str, ...] = get_args(MilestoneStatus)
_WP_KINDS: tuple[str, ...] = get_args(WpKind)
_WP_DEPTHS: tuple[str, ...] = get_args(WpDepth)
_WP_STATUSES: tuple[str, ...] = get_args(WpStatus)
_CAVEAT_KINDS: tuple[str, ...] = get_args(CaveatKind)
_CAVEAT_STATES: tuple[str, ...] = get_args(CaveatState)

_DOCUMENT_KEYS = frozenset({"format", "format_version", "milestones"})
_MILESTONE_KEYS = frozenset(
    {"id", "seq", "id_series", "title", "mtype", "status", "description", "next_wp_seq", "depends_on", "caveats", "wps"}
)
_WP_KEYS = frozenset({"id", "seq", "title", "kind", "depth", "scope", "calls", "status", "depends_on", "caveats"})
_CAVEAT_KEYS = frozenset({"kind", "text", "state"})


class InterchangeError(ValueError):
    """A document or target state that interchange refuses. Raised before any row is written.

    Engine and storage failures are not wrapped: they arrive as StoreError with their catalogue codes.
    """


# ---------------------------------------------------------------------------
# Export


def export_json(conn: sqlite3.Connection) -> str:
    """Return the whole roadmap as canonical JSON text, ending with a newline.

    All reads run in one read transaction, so the document is one consistent snapshot even while another
    process writes. The connection must not already be in a transaction. The function never writes. A storage
    failure raises StoreError.
    """
    with _read_snapshot(conn):
        milestones = [_milestone_doc(conn, m) for m in list_milestones(conn)]
    return _canonical_dumps({"format": FORMAT, "format_version": FORMAT_VERSION, "milestones": milestones})


def _milestone_doc(conn: sqlite3.Connection, m: Milestone) -> dict[str, Any]:
    return {
        "id": m.id,
        "seq": m.seq,
        "id_series": m.id_series,
        "title": m.title,
        "mtype": m.mtype,
        "status": m.status,
        "description": m.description,
        "next_wp_seq": m.next_wp_seq,
        "depends_on": list_milestone_dependencies(conn, m.id),
        "caveats": _caveats_doc(list_caveats(conn, milestone_id=m.id)),
        "wps": [_wp_doc(conn, w) for w in list_wps(conn, m.id)],
    }


def _wp_doc(conn: sqlite3.Connection, w: Wp) -> dict[str, Any]:
    return {
        "id": w.id,
        "seq": w.seq,
        "title": w.title,
        "kind": w.kind,
        "depth": w.depth,
        "scope": w.scope,
        "calls": w.calls,
        "status": w.status,
        "depends_on": list_wp_dependencies(conn, w.id),
        "caveats": _caveats_doc(list_caveats(conn, wp_id=w.id)),
    }


def _caveats_doc(caveats: list[Any]) -> list[dict[str, Any]]:
    # Caveat row IDs and revisions are deliberately left out: they are not stable across an import.
    return [{"kind": c.kind, "text": c.text, "state": c.state} for c in caveats]


def _canonical_dumps(document: dict[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


@contextmanager
def _read_snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    # A deferred BEGIN takes no lock; the first SELECT fixes the WAL snapshot that all reads then share.
    if conn.in_transaction:
        raise RuntimeError("export_json needs a connection with no open transaction")
    try:
        conn.execute("BEGIN")
    except sqlite3.Error as exc:
        raise map_error(exc, "read") from exc
    try:
        yield
    finally:
        conn.execute("ROLLBACK")


# ---------------------------------------------------------------------------
# Import


def import_json(conn: sqlite3.Connection, text: str) -> int:
    """Validate a canonical document and load it into an empty roadmap. Return the revision after the import.

    Raises InterchangeError for malformed JSON, a document that breaks the format rules, or a target that
    already has milestones. Raises StoreError for engine rejections (unknown_id, dependency_cycle) and for
    storage failures. On any exception nothing is written. A document with no milestones is valid: nothing is
    written, and the current revision is returned.
    """
    milestones = _parse_document(text)
    with transaction(conn) as tx:
        if list_milestones(tx):
            raise InterchangeError("target roadmap already has milestones; import needs an empty store")
        if not milestones:
            return get_revision(tx)
        writes = Writes(tx)
        _write_milestones(writes, milestones)
        return writes.revision()


def _parse_document(text: str) -> list[dict[str, Any]]:
    try:
        document = json.loads(text, object_pairs_hook=_pairs_without_duplicates, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise InterchangeError(f"document is not valid JSON: {exc.msg} at line {exc.lineno}") from exc
    top = _mapping(document, "document")
    _exact_keys(top, _DOCUMENT_KEYS, "document")
    if top["format"] != FORMAT:
        raise InterchangeError(f"document.format must be {FORMAT!r}")
    if _int(top["format_version"], "document.format_version", minimum=0) != FORMAT_VERSION:
        raise InterchangeError(f"document.format_version must be {FORMAT_VERSION}")
    milestones = _validate_milestones(top["milestones"])
    return milestones


def _validate_milestones(raw: Any) -> list[dict[str, Any]]:
    milestones = [
        _milestone(item, f"milestones[{index}]") for index, item in enumerate(_list(raw, "milestones"))
    ]
    milestone_ids = [m["id"] for m in milestones]
    if len(set(milestone_ids)) != len(milestone_ids):
        raise InterchangeError("milestone IDs must be unique")

    wp_ids: list[str] = [w["id"] for m in milestones for w in m["wps"]]
    if len(set(wp_ids)) != len(wp_ids):
        raise InterchangeError("WP IDs must be unique")

    # Edges are checked after every ID is known, so a dependency may name a later milestone or WP.
    _check_dependency_graph(
        set(milestone_ids), {m["id"]: m["depends_on"] for m in milestones}, entity="milestone"
    )
    _check_dependency_graph(set(wp_ids), {w["id"]: w["depends_on"] for m in milestones for w in m["wps"]}, entity="wp")
    return milestones


def _check_dependency_graph(known_ids: set[str], edges: dict[str, list[str]], *, entity: Literal["milestone", "wp"]) -> None:
    for source, targets in edges.items():
        for target in targets:
            check_edge_endpoints((source, target), entity=entity, known_ids=known_ids)
    topological_order(edges, edge_kind=entity)


def _milestone(item: Any, where: str) -> dict[str, Any]:
    m = _mapping(item, where)
    _exact_keys(m, _MILESTONE_KEYS, where)
    series = _choice(m["id_series"], _ID_SERIES, f"{where}.id_series")
    seq = _int(m["seq"], f"{where}.seq", minimum=1)
    try:
        expected_id = milestone_id_for(series, seq)  # type: ignore[arg-type]
    except ValueError as exc:
        raise InterchangeError(f"{where}: {exc}") from exc
    if m["id"] != expected_id:
        raise InterchangeError(f"{where}.id must be {expected_id!r} for seq {seq} in {series}")
    _choice(m["mtype"], _MILESTONE_TYPES, f"{where}.mtype")
    _choice(m["status"], _MILESTONE_STATUSES, f"{where}.status")
    _text(m["title"], f"{where}.title")
    _text(m["description"], f"{where}.description")
    next_wp_seq = _int(m["next_wp_seq"], f"{where}.next_wp_seq", minimum=1)
    _id_list(m["depends_on"], f"{where}.depends_on")
    _caveats(m["caveats"], f"{where}.caveats")

    wps = [_wp(w, f"{where}.wps[{i}]", expected_id) for i, w in enumerate(_list(m["wps"], f"{where}.wps"))]
    seqs = [w["seq"] for w in wps]
    if len(set(seqs)) != len(seqs):
        raise InterchangeError(f"{where}: WP seq values must be unique")
    if seqs and next_wp_seq <= max(seqs):
        raise InterchangeError(f"{where}.next_wp_seq must be above the highest WP seq")
    return m


def _wp(item: Any, where: str, milestone_id: str) -> dict[str, Any]:
    w = _mapping(item, where)
    _exact_keys(w, _WP_KEYS, where)
    seq = _int(w["seq"], f"{where}.seq", minimum=1)
    expected_id = f"{milestone_id}.WP{seq}"
    if w["id"] != expected_id:
        raise InterchangeError(f"{where}.id must be {expected_id!r}")
    _text(w["title"], f"{where}.title", min_len=1, max_len=WP_TITLE_MAX)
    _choice(w["kind"], _WP_KINDS, f"{where}.kind")
    _choice(w["depth"], _WP_DEPTHS, f"{where}.depth")
    _choice(w["status"], _WP_STATUSES, f"{where}.status")
    _text(w["scope"], f"{where}.scope")
    if w["calls"] is not None:
        _int(w["calls"], f"{where}.calls", minimum=0)
    _id_list(w["depends_on"], f"{where}.depends_on")
    _caveats(w["caveats"], f"{where}.caveats")
    return w


def _caveats(raw: Any, where: str) -> None:
    for index, item in enumerate(_list(raw, where)):
        c = _mapping(item, f"{where}[{index}]")
        _exact_keys(c, _CAVEAT_KEYS, f"{where}[{index}]")
        _choice(c["kind"], _CAVEAT_KINDS, f"{where}[{index}].kind")
        _choice(c["state"], _CAVEAT_STATES, f"{where}[{index}].state")
        _text(c["text"], f"{where}[{index}].text", min_len=1, max_len=CAVEAT_TEXT_MAX)


def _write_milestones(writes: Writes, milestones: list[dict[str, Any]]) -> None:
    # Milestone and WP rows are inserted with their document IDs, so the store's counter-based insert
    # primitives (which allocate) cannot be used here. Every row takes the one revision of this transaction.
    tx = writes.conn
    revision = writes.revision()
    for m in milestones:
        tx.execute(
            "INSERT INTO milestone (id, seq, id_series, title, mtype, status, description, next_wp_seq,"
            " updated_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                m["id"],
                m["seq"],
                m["id_series"],
                m["title"],
                m["mtype"],
                m["status"],
                m["description"],
                m["next_wp_seq"],
                revision,
            ),
        )
        for w in m["wps"]:
            tx.execute(
                "INSERT INTO wp (id, milestone_id, seq, title, kind, depth, scope, calls, status, updated_revision)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    w["id"],
                    m["id"],
                    w["seq"],
                    w["title"],
                    w["kind"],
                    w["depth"],
                    w["scope"],
                    w["calls"],
                    w["status"],
                    revision,
                ),
            )

    for series in _ID_SERIES:
        seqs = [m["seq"] for m in milestones if m["id_series"] == series]
        next_value = max(seqs) + 1 if seqs else _SERIES_SEED[series]
        updated = tx.execute("UPDATE id_counter SET next_value = ? WHERE series = ?", (next_value, series))
        if updated.rowcount != 1:
            raise StoreError(
                "storage_error",
                f"id series {series!r} is missing",
                retryable=False,
                details={"series": series, "sqlite_code": None},
            )

    for m in milestones:
        for target in m["depends_on"]:
            add_milestone_dependency_in_tx(writes, m["id"], target)
    for m in milestones:
        for w in m["wps"]:
            for target in w["depends_on"]:
                add_wp_dependency_in_tx(writes, w["id"], target)

    for m in milestones:
        for c in m["caveats"]:
            _insert_caveat(writes, c, milestone_id=m["id"])
    for m in milestones:
        for w in m["wps"]:
            for c in w["caveats"]:
                _insert_caveat(writes, c, wp_id=w["id"])


def _insert_caveat(
    writes: Writes, caveat: dict[str, Any], *, milestone_id: str | None = None, wp_id: str | None = None
) -> None:
    inserted = insert_caveat_in_tx(
        writes, kind=caveat["kind"], text=caveat["text"], milestone_id=milestone_id, wp_id=wp_id
    )
    # Caveats are inserted open; a resolved one is moved in the same transaction, so both revisions match.
    if caveat["state"] == "resolved":
        update_caveat_in_tx(writes, inserted.id, requested_state="resolved")


# ---------------------------------------------------------------------------
# Boundary helpers. Each raises InterchangeError with the document path of the bad value.


def _pairs_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads keeps the last of two equal keys silently; a document must not depend on that.
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InterchangeError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> None:
    raise InterchangeError(f"non-standard JSON constant {name} is not allowed")


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InterchangeError(f"{where} must be an object")
    return value


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise InterchangeError(f"{where} must be an array")
    return value


def _exact_keys(obj: dict[str, Any], expected: frozenset[str], where: str) -> None:
    missing = sorted(expected - obj.keys())
    unknown = sorted(obj.keys() - expected)
    if missing or unknown:
        raise InterchangeError(f"{where} has missing keys {missing} or unknown keys {unknown}")


def _int(value: Any, where: str, *, minimum: int) -> int:
    # bool is a subclass of int in Python; a JSON true must not pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise InterchangeError(f"{where} must be an integer >= {minimum}")
    return value


def _text(value: Any, where: str, *, min_len: int = 0, max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise InterchangeError(f"{where} must be a string")
    if len(value) < min_len or (max_len is not None and len(value) > max_len):
        raise InterchangeError(f"{where} must be {min_len} to {max_len} characters")
    return value


def _choice(value: Any, allowed: tuple[str, ...], where: str) -> str:
    if value not in allowed:
        raise InterchangeError(f"{where} must be one of {', '.join(allowed)}")
    return value


def _id_list(value: Any, where: str) -> list[str]:
    ids = _list(value, where)
    for index, item in enumerate(ids):
        _text(item, f"{where}[{index}]", min_len=1)
    if len(set(ids)) != len(ids):
        raise InterchangeError(f"{where} must not repeat an ID")
    return ids
