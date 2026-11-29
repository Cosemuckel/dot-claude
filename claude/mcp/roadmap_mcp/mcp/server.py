"""Roadmap MCP stdio server: JSON-RPC 2.0 loop, initialize, ping, tools/list, and tools/call dispatch (M4, WP1).

Standard library only. Transport is newline-delimited JSON on stdin and stdout: one JSON-RPC message per line,
written as ASCII so no encoding or newline translation can change the framing. stdout carries protocol messages
only; diagnostics go to stderr.

Tools are advertised from TOOL_SPECS, which lists the six tools in docs/roadmap-mcp-architecture.md. Each tool's
handler is registered in HANDLERS. roadmap_poll and roadmap_status (M4 WP2), roadmap_add and roadmap_plan (M4 WP3),
and roadmap_caveat and roadmap_query (M4 WP4) are registered and publish their argument schemas. roadmap_caveat
supports the attach, update, and resolve actions. A tool without a registered handler
answers tools/call with an internal_error envelope, and its input is described as an untyped object until its work
package publishes a schema.

Errors that reach a client as tool results use the JSON envelope from docs/roadmap-mcp-errors-caveats.md section 3.
Malformed JSON-RPC messages get a JSON-RPC error object instead.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import traceback
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import IO, Any, cast

# store.py sits beside this module and is not a package, so its directory is put on sys.path before the import.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from engine import (  # noqa: E402
    MILESTONE_TRANSITIONS,
    WP_TRANSITIONS,
    MilestoneKind,
    ProjectionLevel,
    build_projection,
    check_caveat_transition,
    check_milestone_done_gate,
    check_milestone_transition,
    check_wp_done_gate,
    check_wp_transition,
    milestone_series_for,
    topological_order,
)
from store import (  # noqa: E402
    CaveatKind,
    CaveatState,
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
    connect,
    get_caveat,
    get_milestone,
    get_revision,
    get_wp,
    insert_caveat_in_tx,
    insert_milestone_in_tx,
    insert_wp_in_tx,
    list_caveats,
    list_milestone_dependencies,
    list_milestones,
    list_wp_dependencies,
    list_wps,
    map_error,
    migrate,
    remove_milestone_dependency_in_tx,
    remove_wp_dependency_in_tx,
    transaction,
    update_caveat_in_tx,
    update_milestone_in_tx,
    update_wp_in_tx,
)

SERVER_NAME = "roadmap"
SERVER_VERSION = "0.1.0"

# Newest first. initialize echoes the client's version when it is listed here and otherwise answers with the newest.
PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

Handler = Callable[[dict[str, Any]], dict[str, Any]]

# (name, read_only, description). Kinds follow the tool surface table in the architecture document.
TOOL_SPECS: tuple[tuple[str, bool, str], ...] = (
    ("roadmap_poll", True, "Read only. Returns the roadmap state at a requested level, the ready WP set, and the state revision."),
    ("roadmap_add", False, "Write. Creates a milestone or a WP; the engine allocates its ID. Rejected if the dependency edges form a cycle."),
    ("roadmap_plan", False, "Write. Sets a milestone plan: its WP set, dependencies, scope, and depth."),
    ("roadmap_status", False, "Write. Changes the status of a milestone or WP. A transition to done runs the completion gates."),
    ("roadmap_caveat", False, "Write. Attaches, updates, or resolves a caveat on a milestone or WP."),
    ("roadmap_query", True, "Read only. Filtered read of milestones, WPs, dependencies, and caveats at a requested level."),
)

_LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3")
_DEFAULT_LEVEL = "L1"

_PENDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Argument schema is published with the tool handler (M4 WP3 to WP4).",
}

_LEVEL_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": list(_LEVELS),
    "description": "Projection level. Defaults to L1.",
}

# One enum for both kinds; the handler rejects a status that the ID's kind does not allow.
_STATUS_VALUES: list[str] = sorted(set(WP_TRANSITIONS) | set(MILESTONE_TRANSITIONS))

_MILESTONE_ID_SCHEMA: dict[str, Any] = {"type": "string", "pattern": r"^M[0-9]+$", "description": "Milestone ID (M<n>)."}
_WP_ID_SCHEMA: dict[str, Any] = {
    "type": "string",
    "pattern": r"^M[0-9]+\.WP[0-9]+$",
    "description": "WP ID (M<n>.WP<n>).",
}
_WP_DEPENDS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": _WP_ID_SCHEMA,
    "uniqueItems": True,
    "description": "WP IDs this WP depends on. Each must exist, or be a new WP of the same plan call by its future ID.",
}
_WP_TITLE_MAX = 60
_WP_TITLE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": _WP_TITLE_MAX,
    "description": "WP title, 1 to 60 characters.",
}
_MTYPES: tuple[str, ...] = ("build", "audit")
_MILESTONE_KINDS: tuple[str, ...] = ("normal", "fix", "perf")
_WP_KINDS: tuple[str, ...] = ("build", "audit", "review")
_WP_DEPTHS: tuple[str, ...] = ("surface", "full")

_ADD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Creates one milestone (entity milestone) or one WP (entity wp). Fields that do not apply to the entity are rejected.",
    "properties": {
        "entity": {"type": "string", "enum": ["milestone", "wp"], "description": "What to create."},
        "title": {"type": "string", "minLength": 1, "description": "Milestone title, or WP title (max 60 characters)."},
        "mtype": {"type": "string", "enum": list(_MTYPES), "description": "Milestone type. Required for a milestone."},
        "milestone_kind": {
            "type": "string",
            "enum": list(_MILESTONE_KINDS),
            "description": "Milestone ID series: normal (M1..M999, long series once short is exhausted), fix or perf (M1000 and up). Defaults to normal.",
        },
        "description": {"type": "string", "description": "Milestone description. Defaults to empty."},
        "milestone_id": {**_MILESTONE_ID_SCHEMA, "description": "Owning milestone. Required for a WP."},
        "wp_kind": {"type": "string", "enum": list(_WP_KINDS), "description": "WP kind. Required for a WP."},
        "depth": {"type": "string", "enum": list(_WP_DEPTHS), "description": "WP depth. Required for a WP."},
        "scope": {"type": "string", "description": "WP scope text. Defaults to empty."},
        "calls": {"type": ["integer", "null"], "minimum": 0, "description": "Planned call count, or null. Defaults to null."},
        "depends_on": {
            "type": "array",
            "items": {"type": "string"},
            "uniqueItems": True,
            "description": "IDs this entity depends on: milestone IDs for a milestone, WP IDs for a WP. Each must already exist.",
        },
        "level": _LEVEL_SCHEMA,
    },
    "required": ["entity", "title"],
    "additionalProperties": False,
}

_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Sets a milestone plan: its milestone dependencies, new WPs, and changes to existing WPs. At least one of depends_on, wps, wp_updates is required.",
    "properties": {
        "id": _MILESTONE_ID_SCHEMA,
        "depends_on": {
            "type": "array",
            "items": _MILESTONE_ID_SCHEMA,
            "uniqueItems": True,
            "description": "Full set of milestone IDs this milestone depends on. Edges not listed are removed. Omit to leave unchanged.",
        },
        "wps": {
            "type": "array",
            "description": "New WPs appended to the milestone, in order.",
            "items": {
                "type": "object",
                "properties": {
                    "title": _WP_TITLE_SCHEMA,
                    "wp_kind": {"type": "string", "enum": list(_WP_KINDS), "description": "WP kind."},
                    "depth": {"type": "string", "enum": list(_WP_DEPTHS), "description": "WP depth."},
                    "scope": {"type": "string", "description": "WP scope text. Defaults to empty."},
                    "calls": {"type": ["integer", "null"], "minimum": 0, "description": "Planned call count, or null."},
                    "depends_on": _WP_DEPENDS_SCHEMA,
                },
                "required": ["title", "wp_kind", "depth"],
                "additionalProperties": False,
            },
        },
        "wp_updates": {
            "type": "array",
            "description": "Changes to existing WPs of this milestone. Depth and kind cannot be changed here.",
            "items": {
                "type": "object",
                "properties": {
                    "id": _WP_ID_SCHEMA,
                    "scope": {"type": "string", "description": "New scope text."},
                    "depends_on": {
                        **_WP_DEPENDS_SCHEMA,
                        "description": "Full set of WP IDs this WP depends on. Edges not listed are removed. Omit to leave unchanged.",
                    },
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        "level": _LEVEL_SCHEMA,
    },
    "required": ["id"],
    "additionalProperties": False,
}

_CAVEAT_ACTIONS: tuple[str, ...] = ("attach", "update", "resolve")
_CAVEAT_KIND_VALUES: tuple[str, ...] = ("blocker", "risk", "note")
_CAVEAT_TEXT_MAX = 500
_ANY_ID_PATTERN = r"^M[0-9]+(\.WP[0-9]+)?$"

_CAVEAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "attach adds an open caveat to the milestone or WP named by id; kind and text are required. update changes the "
        "kind and/or text of the open caveat named by caveat_id. resolve resolves the open caveat named by caveat_id. "
        "A resolved caveat cannot change."
    ),
    "properties": {
        "action": {"type": "string", "enum": list(_CAVEAT_ACTIONS), "description": "attach, update, or resolve."},
        "id": {
            "type": "string",
            "pattern": _ANY_ID_PATTERN,
            "description": "attach only: owner milestone ID (M<n>) or WP ID (M<n>.WP<n>).",
        },
        "caveat_id": {"type": "integer", "minimum": 1, "description": "update and resolve only: caveat ID."},
        "kind": {
            "type": "string",
            "enum": list(_CAVEAT_KIND_VALUES),
            "description": "Caveat kind. blocker blocks the done transition of its owner; risk and note never block.",
        },
        "text": {
            "type": "string",
            "minLength": 1,
            "maxLength": _CAVEAT_TEXT_MAX,
            "description": "Caveat text, 1 to 500 characters.",
        },
        "level": _LEVEL_SCHEMA,
    },
    "required": ["action"],
    "additionalProperties": False,
}

_QUERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Filtered read. id narrows to a milestone (M<n>) with its WPs, or to a WP (M<n>.WP<n>) with its milestone. "
        "status keeps rows with that status; a milestone is kept when its own status matches or one of its WPs does. "
        "Returns no ready list."
    ),
    "properties": {
        "id": {
            "type": "string",
            "pattern": _ANY_ID_PATTERN,
            "description": "Milestone ID (M<n>) or WP ID (M<n>.WP<n>) to narrow to.",
        },
        "status": {"type": "string", "enum": _STATUS_VALUES, "description": "Keep only rows with this status."},
        "level": _LEVEL_SCHEMA,
    },
    "additionalProperties": False,
}

_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "roadmap_poll": {
        "type": "object",
        "properties": {"level": _LEVEL_SCHEMA},
        "additionalProperties": False,
    },
    "roadmap_status": {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Milestone ID (M<n>) or WP ID (M<n>.WP<n>)."},
            "status": {
                "type": "string",
                "enum": _STATUS_VALUES,
                "description": "Requested status. Must be a status allowed for the kind of the ID.",
            },
            "level": _LEVEL_SCHEMA,
        },
        "required": ["id", "status"],
        "additionalProperties": False,
    },
    "roadmap_add": _ADD_SCHEMA,
    "roadmap_plan": _PLAN_SCHEMA,
    "roadmap_caveat": _CAVEAT_SCHEMA,
    "roadmap_query": _QUERY_SCHEMA,
}

TOOLS: tuple[dict[str, Any], ...] = tuple(
    {
        "name": name,
        "description": description,
        "inputSchema": _INPUT_SCHEMAS.get(name, _PENDING_SCHEMA),
        "annotations": {"readOnlyHint": read_only},
    }
    for name, read_only, description in TOOL_SPECS
)

_TOOL_NAMES = frozenset(name for name, _, _ in TOOL_SPECS)

# Tool name -> handler. Filled by the handler work packages; the handler returns the success object.
HANDLERS: dict[str, Handler] = {}


def _dump(obj: Any) -> str:
    # ensure_ascii keeps every byte of the output ASCII, so the stdout encoding never matters.
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": _dump(payload)}], "isError": is_error}


def _tool_error(code: str, message: str, *, retryable: bool, details: dict[str, Any]) -> dict[str, Any]:
    envelope = {"ok": False, "error": {"code": code, "message": message, "retryable": retryable, "details": details}}
    return _tool_result(envelope, is_error=True)


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str):
        return _tool_error("invalid_input", "tool name must be a string", retryable=False,
                           details={"field": "name", "reason": "must be a string"})
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _tool_error("invalid_input", "tool arguments must be a JSON object", retryable=False,
                           details={"field": "arguments", "reason": "must be an object"})
    if name not in _TOOL_NAMES:
        return _tool_error("unknown_tool", f"unknown tool: {name}", retryable=False, details={"tool": name})
    handler = HANDLERS.get(name)
    if handler is None:
        return _tool_error("internal_error", f"no handler is registered for {name}", retryable=False, details={})
    try:
        return _tool_result(handler(arguments), is_error=False)
    except StoreError as exc:
        return _tool_error(exc.code, exc.message, retryable=exc.retryable, details=exc.details)
    except Exception:
        # The contract requires the cause on stderr and no stack trace in the response.
        traceback.print_exc(file=sys.stderr)
        return _tool_error("internal_error", "internal error; see server stderr", retryable=False, details={})


def _initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
    }


def _tools_list(_params: dict[str, Any]) -> dict[str, Any]:
    return {"tools": list(TOOLS)}


def _tools_call(params: dict[str, Any]) -> dict[str, Any]:
    return _call_tool(params)


def _ping(_params: dict[str, Any]) -> dict[str, Any]:
    return {}


_WP_ID_RE = re.compile(r"M[0-9]+\.WP[0-9]+")
_MILESTONE_ID_RE = re.compile(r"M[0-9]+")


def _invalid(field: str, reason: str) -> StoreError:
    return StoreError("invalid_input", f"{field}: {reason}", retryable=False, details={"field": field, "reason": reason})


def _unknown_id(entity: str, id_: str, role: str) -> StoreError:
    return StoreError(
        "unknown_id", f"no {entity} with ID {id_}", retryable=False, details={"entity": entity, "id": id_, "role": role}
    )


def _check_arguments(arguments: dict[str, Any], allowed: frozenset[str]) -> None:
    for key in arguments:
        if key not in allowed:
            raise _invalid(key, "unknown argument")


def _required_text(arguments: dict[str, Any], field: str) -> str:
    value = arguments.get(field)
    if value is None:
        raise _invalid(field, "is required")
    if not isinstance(value, str) or not value:
        raise _invalid(field, "must be a non-empty string")
    return value


def _level_argument(arguments: dict[str, Any]) -> ProjectionLevel:
    value = arguments.get("level", _DEFAULT_LEVEL)
    if not isinstance(value, str) or value not in _LEVELS:
        raise _invalid("level", "must be one of L0, L1, L2, L3")
    return cast(ProjectionLevel, value)


def _open_store() -> sqlite3.Connection:
    # Migration runs on every call: it is a no-op at the current version, and it refuses a newer database.
    conn = connect()
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _project(conn: sqlite3.Connection, level: ProjectionLevel, *, include_ready: bool) -> dict[str, Any]:
    # The revision is read before the rows. A write that commits in between leaves the rows newer than the
    # revision, so a caller that compares revisions polls again instead of missing the change.
    revision = get_revision(conn)
    milestones = list_milestones(conn)
    wps = [wp for m in milestones for wp in list_wps(conn, m.id)]
    caveats = [c for m in milestones for c in list_caveats(conn, milestone_id=m.id)]
    caveats += [c for wp in wps for c in list_caveats(conn, wp_id=wp.id)]
    return build_projection(
        level,
        revision=revision,
        milestones=milestones,
        wps=wps,
        caveats=caveats,
        milestone_depends_on={m.id: list_milestone_dependencies(conn, m.id) for m in milestones},
        wp_depends_on={wp.id: list_wp_dependencies(conn, wp.id) for wp in wps},
        include_ready=include_ready,
    )


def _poll(arguments: dict[str, Any]) -> dict[str, Any]:
    _check_arguments(arguments, frozenset({"level"}))
    level = _level_argument(arguments)
    conn = _open_store()
    try:
        return {"ok": True, **_project(conn, level, include_ready=True)}
    finally:
        conn.close()


def _open_blocker_ids(caveats: list[Any]) -> list[int]:
    return [c.id for c in caveats if c.state == "open" and c.kind == "blocker"]


def _gate_outcome(caveats: list[Any]) -> dict[str, Any]:
    # Called only after the gate passed, so no open blocker remains; open risk and note caveats are warnings.
    return {"result": "pass", "warnings": [{"caveat_id": c.id, "kind": c.kind} for c in caveats if c.state == "open"]}


# The two status handlers run inside the caller's write transaction: the read, the gate check, and the write
# are one unit, so no concurrent writer can change a dependency or a caveat between the check and the update.
def _set_wp_status(writes: Writes, wp_id: str, requested: WpStatus) -> dict[str, Any] | None:
    conn = writes.conn
    wp = get_wp(conn, wp_id)
    if wp is None:
        raise _unknown_id("wp", wp_id, "target")
    check_wp_transition(wp.status, requested, id_=wp_id)
    gate = None
    if requested == "done":
        dependency_statuses: dict[str, WpStatus] = {}
        for dep_id in list_wp_dependencies(conn, wp_id):
            dep = get_wp(conn, dep_id)
            if dep is None:
                raise _unknown_id("wp", dep_id, "dependency")
            dependency_statuses[dep_id] = dep.status
        caveats = list_caveats(conn, wp_id=wp_id)
        check_wp_done_gate(wp_id, dependency_statuses, _open_blocker_ids(caveats))
        gate = _gate_outcome(caveats)
    update_wp_in_tx(writes, wp_id, status=requested)
    return gate


def _set_milestone_status(writes: Writes, milestone_id: str, requested: MilestoneStatus) -> dict[str, Any] | None:
    conn = writes.conn
    milestone = get_milestone(conn, milestone_id)
    if milestone is None:
        raise _unknown_id("milestone", milestone_id, "target")
    check_milestone_transition(milestone.status, requested, id_=milestone_id)
    gate = None
    if requested == "done":
        dependency_statuses: dict[str, MilestoneStatus] = {}
        for dep_id in list_milestone_dependencies(conn, milestone_id):
            dep = get_milestone(conn, dep_id)
            if dep is None:
                raise _unknown_id("milestone", dep_id, "dependency")
            dependency_statuses[dep_id] = dep.status
        wp_statuses = {wp.id: wp.status for wp in list_wps(conn, milestone_id)}
        caveats = list_caveats(conn, milestone_id=milestone_id)
        check_milestone_done_gate(milestone_id, dependency_statuses, wp_statuses, _open_blocker_ids(caveats))
        gate = _gate_outcome(caveats)
    update_milestone_in_tx(writes, milestone_id, status=requested)
    return gate


def _find_row(projection: dict[str, Any], entity_id: str) -> dict[str, Any]:
    for milestone in projection["milestones"]:
        if milestone["id"] == entity_id:
            return milestone
    # WPs sit under their milestone at L2 and L3 and in the flat "wps" list at L0 and L1.
    candidates = list(projection.get("wps", []))
    for milestone in projection["milestones"]:
        candidates.extend(milestone.get("wps", []))
    for row in candidates:
        if row["id"] == entity_id:
            return row
    raise RuntimeError(f"{entity_id} is missing from the projection after its status write")


def _status(arguments: dict[str, Any]) -> dict[str, Any]:
    _check_arguments(arguments, frozenset({"id", "status", "level"}))
    entity_id = _required_text(arguments, "id")
    requested = _required_text(arguments, "status")
    level = _level_argument(arguments)
    if _WP_ID_RE.fullmatch(entity_id):
        if requested not in WP_TRANSITIONS:
            raise _invalid("status", f"{requested!r} is not a WP status")
    elif _MILESTONE_ID_RE.fullmatch(entity_id):
        if requested not in MILESTONE_TRANSITIONS:
            raise _invalid("status", f"{requested!r} is not a milestone status")
    else:
        raise _invalid("id", "must be a milestone ID (M<n>) or a WP ID (M<n>.WP<n>)")

    conn = _open_store()
    try:
        with transaction(conn) as tx:
            writes = Writes(tx)
            if _WP_ID_RE.fullmatch(entity_id):
                gate = _set_wp_status(writes, entity_id, cast(WpStatus, requested))
            else:
                gate = _set_milestone_status(writes, entity_id, cast(MilestoneStatus, requested))
            projection = _project(tx, level, include_ready=False)
    finally:
        conn.close()
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "gate": gate,
        "row": _find_row(projection, entity_id),
    }


_ADD_MILESTONE_FIELDS = frozenset({"entity", "title", "mtype", "milestone_kind", "description", "depends_on", "level"})
_ADD_WP_FIELDS = frozenset({"entity", "title", "milestone_id", "wp_kind", "depth", "scope", "calls", "depends_on", "level"})
_PLAN_FIELDS = frozenset({"id", "depends_on", "wps", "wp_updates", "level"})
_PLAN_WP_FIELDS = frozenset({"title", "wp_kind", "depth", "scope", "calls", "depends_on"})
_PLAN_UPDATE_FIELDS = frozenset({"id", "scope", "depends_on"})


def _enum_value(value: Any, field: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(field, f"must be one of {', '.join(allowed)}")
    return value


def _enum_argument(arguments: dict[str, Any], field: str, allowed: tuple[str, ...], *, default: str | None = None) -> str:
    value = arguments.get(field, default)
    if value is None:
        raise _invalid(field, "is required")
    return _enum_value(value, field, allowed)


def _title_value(value: Any, field: str, *, max_length: int | None) -> str:
    if value is None:
        raise _invalid(field, "is required")
    if not isinstance(value, str) or not value:
        raise _invalid(field, "must be a non-empty string")
    if max_length is not None and len(value) > max_length:
        raise _invalid(field, f"must be at most {max_length} characters")
    return value


def _optional_text(value: Any, field: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise _invalid(field, "must be a string")
    return value


def _calls_value(value: Any, field: str) -> int | None:
    # bool is excluded because Python treats it as an int.
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _invalid(field, "must be a non-negative integer or null")
    return value


def _id_value(value: Any, field: str, pattern: re.Pattern[str]) -> str:
    if value is None:
        raise _invalid(field, "is required")
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise _invalid(field, f"must match {pattern.pattern}")
    return value


def _id_list(value: Any, field: str, pattern: re.Pattern[str]) -> list[str]:
    if not isinstance(value, list):
        raise _invalid(field, "must be an array of IDs")
    ids: list[str] = []
    for item in value:
        checked = _id_value(item, field, pattern)
        if checked in ids:
            raise _invalid(field, f"duplicate ID {checked}")
        ids.append(checked)
    return ids


def _object_list(value: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _invalid(field, "must be an array of objects")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise _invalid(f"{field}[{index}]", "must be an object")
    return value


def _short_series_next_value(conn: sqlite3.Connection) -> int:
    # Read-only: the store has no counter getter, and the engine's series policy needs this value.
    try:
        row = conn.execute("SELECT next_value FROM id_counter WHERE series = 'milestone_short'").fetchone()
    except sqlite3.Error as exc:
        raise map_error(exc, "read") from exc
    if row is None:
        raise StoreError(
            "storage_error",
            "id series 'milestone_short' is missing",
            retryable=False,
            details={"series": "milestone_short", "sqlite_code": None},
        )
    return int(row[0])


def _all_wps(conn: sqlite3.Connection) -> list[Wp]:
    return [wp for m in list_milestones(conn) for wp in list_wps(conn, m.id)]


def _require_milestone(conn: sqlite3.Connection, milestone_id: str) -> Milestone:
    milestone = get_milestone(conn, milestone_id)
    if milestone is None:
        raise _unknown_id("milestone", milestone_id, "target")
    return milestone


def _add_milestone(conn: sqlite3.Connection, arguments: dict[str, Any], level: ProjectionLevel) -> dict[str, Any]:
    # Every field is validated before any unknown_id check; the lookups and the writes share one transaction.
    title = _title_value(arguments.get("title"), "title", max_length=None)
    mtype = _enum_argument(arguments, "mtype", _MTYPES)
    kind = _enum_argument(arguments, "milestone_kind", _MILESTONE_KINDS, default="normal")
    description = _optional_text(arguments.get("description"), "description")
    depends_on = _id_list(arguments.get("depends_on", []), "depends_on", _MILESTONE_ID_RE)
    with transaction(conn) as tx:
        writes = Writes(tx)
        known = {m.id for m in list_milestones(tx)}
        for dep in depends_on:
            if dep not in known:
                raise _unknown_id("milestone", dep, "dependency")
        # A new milestone has no incoming edges, so it cannot close a cycle; only the endpoints need checking.
        series = milestone_series_for(cast(MilestoneKind, kind), _short_series_next_value(tx))
        milestone = insert_milestone_in_tx(
            writes, series=series, title=title, mtype=cast(MilestoneType, mtype), description=description
        )
        for dep in depends_on:
            add_milestone_dependency_in_tx(writes, milestone.id, dep)
        projection = _project(tx, level, include_ready=False)
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "row": _find_row(projection, milestone.id),
    }


def _add_wp(conn: sqlite3.Connection, arguments: dict[str, Any], level: ProjectionLevel) -> dict[str, Any]:
    # Field validation runs before the milestone lookup, so a bad field reports invalid_input even when the
    # milestone is also unknown (error catalogue check order).
    milestone_id = _id_value(arguments.get("milestone_id"), "milestone_id", _MILESTONE_ID_RE)
    title = _title_value(arguments.get("title"), "title", max_length=_WP_TITLE_MAX)
    wp_kind = _enum_argument(arguments, "wp_kind", _WP_KINDS)
    depth = _enum_argument(arguments, "depth", _WP_DEPTHS)
    scope = _optional_text(arguments.get("scope"), "scope")
    calls = _calls_value(arguments.get("calls"), "calls")
    depends_on = _id_list(arguments.get("depends_on", []), "depends_on", _WP_ID_RE)
    with transaction(conn) as tx:
        writes = Writes(tx)
        _require_milestone(tx, milestone_id)
        known = {wp.id for wp in _all_wps(tx)}
        for dep in depends_on:
            if dep not in known:
                raise _unknown_id("wp", dep, "dependency")
        # The new WP has no incoming edges, so it cannot close a cycle; only the endpoints need checking.
        wp = insert_wp_in_tx(
            writes,
            milestone_id,
            title=title,
            kind=cast(WpKind, wp_kind),
            depth=cast(WpDepth, depth),
            scope=scope,
            calls=calls,
        )
        for dep in depends_on:
            add_wp_dependency_in_tx(writes, wp.id, dep)
        projection = _project(tx, level, include_ready=False)
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "row": _find_row(projection, wp.id),
    }


def _add(arguments: dict[str, Any]) -> dict[str, Any]:
    entity = _enum_argument(arguments, "entity", ("milestone", "wp"))
    _check_arguments(arguments, _ADD_MILESTONE_FIELDS if entity == "milestone" else _ADD_WP_FIELDS)
    level = _level_argument(arguments)
    conn = _open_store()
    try:
        if entity == "milestone":
            return _add_milestone(conn, arguments, level)
        return _add_wp(conn, arguments, level)
    finally:
        conn.close()


def _parse_plan_wp(spec: dict[str, Any], index: int) -> dict[str, Any]:
    field = f"wps[{index}]"
    _check_arguments(spec, _PLAN_WP_FIELDS)
    return {
        "title": _title_value(spec.get("title"), f"{field}.title", max_length=_WP_TITLE_MAX),
        "wp_kind": _enum_argument(spec, "wp_kind", _WP_KINDS),
        "depth": _enum_argument(spec, "depth", _WP_DEPTHS),
        "scope": _optional_text(spec.get("scope"), f"{field}.scope"),
        "calls": _calls_value(spec.get("calls"), f"{field}.calls"),
        "depends_on": _id_list(spec.get("depends_on", []), f"{field}.depends_on", _WP_ID_RE),
    }


def _parse_plan_update(update: dict[str, Any], index: int) -> dict[str, Any]:
    field = f"wp_updates[{index}]"
    _check_arguments(update, _PLAN_UPDATE_FIELDS)
    scope = None if update.get("scope") is None else _optional_text(update.get("scope"), f"{field}.scope")
    depends_on = (
        None if update.get("depends_on") is None else _id_list(update["depends_on"], f"{field}.depends_on", _WP_ID_RE)
    )
    if scope is None and depends_on is None:
        raise _invalid(field, "needs scope or depends_on")
    return {
        "id": _id_value(update.get("id"), f"{field}.id", _WP_ID_RE),
        "scope": scope,
        "depends_on": depends_on,
    }


def _unique(ids: list[str]) -> list[str]:
    return list(dict.fromkeys(ids))


def _plan(arguments: dict[str, Any]) -> dict[str, Any]:
    _check_arguments(arguments, _PLAN_FIELDS)
    milestone_id = _id_value(arguments.get("id"), "id", _MILESTONE_ID_RE)
    level = _level_argument(arguments)
    milestone_deps = (
        None if arguments.get("depends_on") is None else _id_list(arguments["depends_on"], "depends_on", _MILESTONE_ID_RE)
    )
    specs = [_parse_plan_wp(s, i) for i, s in enumerate(_object_list(arguments.get("wps", []), "wps"))]
    updates = [_parse_plan_update(u, i) for i, u in enumerate(_object_list(arguments.get("wp_updates", []), "wp_updates"))]
    if milestone_deps is None and not specs and not updates:
        raise _invalid("id", "nothing to plan; supply depends_on, wps, or wp_updates")

    conn = _open_store()
    try:
        # One write transaction: every read, check, and write below sees and commits one consistent state, and a
        # failure at any point rolls back the whole plan (no partial edges, WPs, or revision bump).
        with transaction(conn) as tx:
            writes = Writes(tx)
            milestone = _require_milestone(tx, milestone_id)
            milestones = list_milestones(tx)
            known_milestones = {m.id for m in milestones}
            all_wps = _all_wps(tx)
            own_wp_ids = {wp.id for wp in all_wps if wp.milestone_id == milestone_id}
            current_milestone_deps = list_milestone_dependencies(tx, milestone_id)

            # Validate every change before the first write, in error-catalogue order: unknown IDs first, then
            # cycles. Cycle checks run on the post-change graph.
            if milestone_deps is not None:
                for dep in milestone_deps:
                    if dep not in known_milestones:
                        raise _unknown_id("milestone", dep, "dependency")
            for update in updates:
                if update["id"] not in own_wp_ids:
                    raise _unknown_id("wp", update["id"], "target")
            # New WP IDs follow milestone.next_wp_seq; insert_wp_in_tx below checks that the prediction held.
            predicted = [f"{milestone_id}.WP{milestone.next_wp_seq + i}" for i in range(len(specs))]
            known_wps = {wp.id for wp in all_wps} | set(predicted)
            for deps in [*(s["depends_on"] for s in specs), *(u["depends_on"] or [] for u in updates)]:
                for dep in deps:
                    if dep not in known_wps:
                        raise _unknown_id("wp", dep, "dependency")

            milestone_adjacency: dict[str, list[str]] = {
                m.id: list_milestone_dependencies(tx, m.id) for m in milestones
            }
            if milestone_deps is not None:
                milestone_adjacency[milestone_id] = milestone_deps
                topological_order(milestone_adjacency, edge_kind="milestone")

            wp_adjacency: dict[str, list[str]] = {wp.id: list_wp_dependencies(tx, wp.id) for wp in all_wps}
            for new_id, spec in zip(predicted, specs):
                wp_adjacency[new_id] = spec["depends_on"]
            for update in updates:
                if update["depends_on"] is not None:
                    wp_adjacency[update["id"]] = update["depends_on"]
            topological_order(wp_adjacency, edge_kind="wp")

            # Writes.
            if milestone_deps is not None:
                for dep in sorted(set(current_milestone_deps) - set(milestone_deps)):
                    remove_milestone_dependency_in_tx(writes, milestone_id, dep)
                for dep in milestone_deps:
                    if dep not in current_milestone_deps:
                        add_milestone_dependency_in_tx(writes, milestone_id, dep)

            created: list[str] = []
            for new_id, spec in zip(predicted, specs):
                wp = insert_wp_in_tx(
                    writes,
                    milestone_id,
                    title=spec["title"],
                    kind=cast(WpKind, spec["wp_kind"]),
                    depth=cast(WpDepth, spec["depth"]),
                    scope=spec["scope"],
                    calls=spec["calls"],
                )
                if wp.id != new_id:
                    raise StoreError(
                        "storage_error",
                        f"WP sequence of {milestone_id} changed during the plan; retry",
                        retryable=True,
                        details={"expected": new_id, "actual": wp.id, "sqlite_code": None},
                    )
                created.append(wp.id)
            # Edges are added after every new WP exists, so a new WP can depend on another new WP of this call.
            for new_id, spec in zip(created, specs):
                for dep in spec["depends_on"]:
                    add_wp_dependency_in_tx(writes, new_id, dep)

            for update in updates:
                if update["scope"] is not None:
                    update_wp_in_tx(writes, update["id"], scope=update["scope"])
                if update["depends_on"] is not None:
                    current = set(list_wp_dependencies(tx, update["id"]))
                    for dep in sorted(current - set(update["depends_on"])):
                        remove_wp_dependency_in_tx(writes, update["id"], dep)
                    for dep in update["depends_on"]:
                        if dep not in current:
                            add_wp_dependency_in_tx(writes, update["id"], dep)

            projection = _project(tx, level, include_ready=False)
    finally:
        conn.close()
    touched = _unique([milestone_id, *created, *(u["id"] for u in updates)])
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "rows": [_find_row(projection, entity_id) for entity_id in touched],
    }


_ANY_ID_RE = re.compile(r"M[0-9]+(?:\.WP[0-9]+)?")
_CAVEAT_ACTION_FIELDS: dict[str, frozenset[str]] = {
    "attach": frozenset({"action", "id", "kind", "text", "level"}),
    "update": frozenset({"action", "caveat_id", "kind", "text", "level"}),
    "resolve": frozenset({"action", "caveat_id", "level"}),
}
_QUERY_FIELDS = frozenset({"id", "status", "level"})


def _caveat_text(value: Any) -> str:
    if value is None:
        raise _invalid("text", "is required")
    if not isinstance(value, str) or not 1 <= len(value) <= _CAVEAT_TEXT_MAX:
        raise _invalid("text", f"must be 1 to {_CAVEAT_TEXT_MAX} characters")
    return value


def _caveat_id_value(value: Any) -> int:
    if value is None:
        raise _invalid("caveat_id", "is required")
    # bool is excluded because Python treats it as an int.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _invalid("caveat_id", "must be a positive integer")
    return value


def _attach_caveat(arguments: dict[str, Any], level: ProjectionLevel) -> dict[str, Any]:
    owner_id = _id_value(arguments.get("id"), "id", _ANY_ID_RE)
    kind = _enum_argument(arguments, "kind", _CAVEAT_KIND_VALUES)
    text = _caveat_text(arguments.get("text"))
    conn = _open_store()
    try:
        with transaction(conn) as tx:
            writes = Writes(tx)
            if _WP_ID_RE.fullmatch(owner_id):
                if get_wp(tx, owner_id) is None:
                    raise _unknown_id("wp", owner_id, "target")
                caveat = insert_caveat_in_tx(writes, kind=cast(CaveatKind, kind), text=text, wp_id=owner_id)
            else:
                if get_milestone(tx, owner_id) is None:
                    raise _unknown_id("milestone", owner_id, "target")
                caveat = insert_caveat_in_tx(writes, kind=cast(CaveatKind, kind), text=text, milestone_id=owner_id)
            projection = _project(tx, level, include_ready=False)
    finally:
        conn.close()
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "caveat": asdict(caveat),
        "row": _find_row(projection, owner_id),
    }


def _change_caveat(action: str, arguments: dict[str, Any], level: ProjectionLevel) -> dict[str, Any]:
    caveat_id = _caveat_id_value(arguments.get("caveat_id"))
    kind: str | None = None
    text: str | None = None
    if action == "update":
        if arguments.get("kind") is not None:
            kind = _enum_value(arguments["kind"], "kind", _CAVEAT_KIND_VALUES)
        if arguments.get("text") is not None:
            text = _caveat_text(arguments["text"])
        if kind is None and text is None:
            raise _invalid("kind", "update needs at least one of kind or text")
    requested_state: CaveatState = "resolved" if action == "resolve" else "open"
    # Unknown IDs are checked first, then the state rules. Both checks and the write share one transaction.
    conn = _open_store()
    try:
        with transaction(conn) as tx:
            writes = Writes(tx)
            current = get_caveat(tx, caveat_id)
            if current is None:
                raise _unknown_id("caveat", caveat_id, "caveat")
            check_caveat_transition(
                caveat_id,
                current_state=current.state,
                requested_state=requested_state,
                current_kind=current.kind,
                requested_kind=cast(CaveatKind, kind or current.kind),
            )
            caveat = update_caveat_in_tx(
                writes,
                caveat_id,
                requested_state=requested_state,
                kind=cast(CaveatKind | None, kind),
                text=text,
            )
            owner_id = caveat.milestone_id if caveat.milestone_id is not None else caveat.wp_id
            if owner_id is None:
                raise StoreError("internal_error", f"caveat {caveat_id} has no owner", retryable=False, details={})
            projection = _project(tx, level, include_ready=False)
    finally:
        conn.close()
    return {
        "ok": True,
        "level": projection["level"],
        "revision": projection["revision"],
        "caveat": asdict(caveat),
        "row": _find_row(projection, owner_id),
    }


def _caveat(arguments: dict[str, Any]) -> dict[str, Any]:
    action = _enum_argument(arguments, "action", _CAVEAT_ACTIONS)
    _check_arguments(arguments, _CAVEAT_ACTION_FIELDS[action])
    level = _level_argument(arguments)
    if action == "attach":
        return _attach_caveat(arguments, level)
    return _change_caveat(action, arguments, level)


def _owner_milestone_id(entity_id: str) -> str:
    return entity_id.partition(".WP")[0]


def _narrow_projection(
    projection: dict[str, Any], entity_id: str | None, status: str | None
) -> dict[str, Any]:
    # L0 and L1 hold WPs in a flat "wps" list; L2 and L3 nest them under their milestone. Both layouts are
    # narrowed by the same rule, so the result does not depend on the level.
    milestones: list[dict[str, Any]] = projection["milestones"]
    flat_wps: list[dict[str, Any]] | None = projection.get("wps")
    all_wps = list(flat_wps or []) + [wp for m in milestones for wp in m.get("wps", [])]

    wp_filter: str | None = None
    milestone_filter: str | None = None
    if entity_id is not None:
        if _WP_ID_RE.fullmatch(entity_id):
            wp_filter = entity_id
            milestone_filter = _owner_milestone_id(entity_id)
        else:
            milestone_filter = entity_id
        known_ids = {m["id"] for m in milestones} | {wp["id"] for wp in all_wps}
        if entity_id not in known_ids:
            raise _unknown_id("wp" if wp_filter is not None else "milestone", entity_id, "target")

    matching = {
        wp["id"]
        for wp in all_wps
        if (wp_filter is None or wp["id"] == wp_filter) and (status is None or wp["status"] == status)
    }
    matching_owners = {_owner_milestone_id(wp_id) for wp_id in matching}
    kept: list[dict[str, Any]] = []
    for m in milestones:
        if milestone_filter is not None and m["id"] != milestone_filter:
            continue
        if status is not None and m["status"] != status and m["id"] not in matching_owners:
            continue
        row = dict(m)
        if "wps" in m:
            row["wps"] = [wp for wp in m["wps"] if wp["id"] in matching]
        kept.append(row)
    out: dict[str, Any] = {"level": projection["level"], "revision": projection["revision"], "milestones": kept}
    if flat_wps is not None:
        out["wps"] = [
            wp
            for wp in flat_wps
            if wp["id"] in matching
            and (milestone_filter is None or _owner_milestone_id(wp["id"]) == milestone_filter)
        ]
    return out


def _query(arguments: dict[str, Any]) -> dict[str, Any]:
    _check_arguments(arguments, _QUERY_FIELDS)
    entity_id = None if arguments.get("id") is None else _id_value(arguments["id"], "id", _ANY_ID_RE)
    status = None if arguments.get("status") is None else _enum_value(arguments["status"], "status", tuple(_STATUS_VALUES))
    level = _level_argument(arguments)
    conn = _open_store()
    try:
        projection = _project(conn, level, include_ready=False)
    finally:
        conn.close()
    return {"ok": True, **_narrow_projection(projection, entity_id, status)}


HANDLERS["roadmap_poll"] = _poll
HANDLERS["roadmap_status"] = _status
HANDLERS["roadmap_add"] = _add
HANDLERS["roadmap_plan"] = _plan
HANDLERS["roadmap_caveat"] = _caveat
HANDLERS["roadmap_query"] = _query


_METHODS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}


def _valid_id(value: Any) -> bool:
    # JSON-RPC allows a string, a number, or null. Booleans are excluded even though Python treats them as ints.
    return value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def handle_message(message: Any) -> dict[str, Any] | None:
    """Return the JSON-RPC response for one decoded message, or None when no response is due.

    Notifications (no "id") never get a response, even when they fail. Batch arrays are rejected because the
    MCP revision this server targets does not use them.
    """
    if isinstance(message, list):
        return _rpc_error(None, INVALID_REQUEST, "batch requests are not supported")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc_error(None, INVALID_REQUEST, "message must be a JSON-RPC 2.0 object")
    if "method" not in message:
        # A response to a server-initiated request. This server sends none, so there is nothing to match.
        return None

    is_notification = "id" not in message
    request_id = message.get("id")
    if not is_notification and not _valid_id(request_id):
        return _rpc_error(None, INVALID_REQUEST, "id must be a string, a number, or null")

    method = message["method"]
    if not isinstance(method, str):
        return None if is_notification else _rpc_error(request_id, INVALID_REQUEST, "method must be a string")

    params = message.get("params", {})
    if not isinstance(params, dict):
        return None if is_notification else _rpc_error(request_id, INVALID_PARAMS, "params must be an object")

    handler = _METHODS.get(method)
    if handler is None:
        return None if is_notification else _rpc_error(request_id, METHOD_NOT_FOUND, f"method not found: {method}")

    result = handler(params)
    return None if is_notification else _rpc_result(request_id, result)


def _reject_constant(name: str) -> None:
    # Python accepts NaN and Infinity by default; they are not JSON, so they are treated as parse errors.
    raise ValueError(f"non-standard JSON constant {name}")


def _process_line(line: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        # RecursionError: json.loads rejects input nested too deeply for the interpreter. It is a parse error, and
        # it must not escape serve() and end the session.
        return _rpc_error(None, PARSE_ERROR, "parse error")
    return handle_message(message)


def serve(reader: IO[bytes], writer: IO[bytes]) -> None:
    """Read newline-delimited messages until EOF, answering each one that is due a response."""
    for raw in reader:
        line = raw.strip()
        if not line:
            continue
        response = _process_line(line)
        if response is not None:
            writer.write(_dump(response).encode("ascii") + b"\n")
            writer.flush()


def main() -> int:
    serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
