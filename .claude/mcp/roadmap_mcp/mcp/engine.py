"""Roadmap engine core: milestone ID series policy and status transition tables (M3, WP1).

Standard library only. Pure domain rules over the store's types. This module holds no SQL and opens no
connections; the caller reads the counter values it needs and passes them in. The store performs the
increment inside the caller's write transaction. The dependency DAG checks (WP2) and the completion gates and
caveat transition check (WP3), the ready-WP solver (WP4), and the L0-L3 projections (WP5) are here as pure
functions over caller-supplied rows, statuses, IDs, and edges.

Rules and tables follow docs/roadmap-mcp-architecture.md (engine, ID series) and
docs/roadmap-mcp-errors-caveats.md section 2 (transitions) and section 3 (error codes).
"""

from __future__ import annotations

import re
import sys
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from pathlib import Path
from typing import Any, Literal

# store.py sits beside this module and is not a package, so its directory is put on sys.path before the
# import. Tests that load both files by path must load this module from the same directory; otherwise
# StoreError classes can differ between two loaded copies of store.py.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from store import (  # noqa: E402
    Caveat,
    CaveatKind,
    CaveatState,
    IdSeries,
    Milestone,
    MilestoneStatus,
    StoreError,
    Wp,
    WpStatus,
)

# Short series: M1..M999 (schema seed for milestone_short has max_value 999). Long series: M1000 and up.
SHORT_SERIES_MAX = 999
LONG_SERIES_FIRST = 1000

# Milestone kinds the policy accepts. "normal" uses the short series; "fix" and "perf" use the long series.
MilestoneKind = Literal["normal", "fix", "perf"]


def milestone_series_for(kind: MilestoneKind, short_next_value: int) -> IdSeries:
    """Return the ID series a new milestone of this kind must allocate from.

    short_next_value is the current id_counter.next_value of milestone_short, which the caller reads
    inside its write transaction. A normal milestone falls back to milestone_long once the short series
    is exhausted (next_value above SHORT_SERIES_MAX), because the schema does not switch series by itself.
    fix and perf milestones always use milestone_long. An unknown kind is a programming error at this
    layer (the server validates arguments first), so it raises ValueError rather than StoreError.
    """
    if kind in ("fix", "perf"):
        return "milestone_long"
    if kind != "normal":
        raise ValueError(f"unknown milestone kind {kind!r}")
    if short_next_value <= SHORT_SERIES_MAX:
        return "milestone_short"
    return "milestone_long"


def check_series_exhaustion(series: IdSeries, next_value: int, max_value: int | None) -> None:
    """Raise StoreError storage_error (reason id_series_exhausted) when the series has no value left.

    max_value is the id_counter.max_value of the series, or None when the series is unbounded
    (milestone_long). The error code is storage_error because the error catalogue has no exhaustion code;
    the same reason string is used by store.insert_milestone, so both report the condition identically.
    """
    if max_value is not None and next_value > max_value:
        raise StoreError(
            "storage_error",
            f"id series {series!r} is exhausted",
            retryable=False,
            details={
                "series": series,
                "reason": "id_series_exhausted",
                "max_value": max_value,
                "sqlite_code": None,
            },
        )


def milestone_id_for(series: IdSeries, seq: int) -> str:
    """Format a milestone ID from a counter value, checking that seq lies in the series range.

    milestone_short yields M1..M999 and milestone_long yields M1000 and up, the same ranges the schema
    CHECK enforces. A value outside its range means the counter or caller is wrong, so it raises
    ValueError instead of producing an ID the store would reject.
    """
    if series == "milestone_short" and not 1 <= seq <= SHORT_SERIES_MAX:
        raise ValueError(f"seq {seq} is outside milestone_short range 1..{SHORT_SERIES_MAX}")
    if series == "milestone_long" and seq < LONG_SERIES_FIRST:
        raise ValueError(f"seq {seq} is below milestone_long range start {LONG_SERIES_FIRST}")
    return f"M{seq}"


# Transition tables from docs/roadmap-mcp-errors-caveats.md section 2. A status absent from a row's
# frozenset is illegal from that row, including the status the entity already has.
WP_TRANSITIONS: Mapping[WpStatus, frozenset[WpStatus]] = {
    "todo": frozenset({"done", "blocked", "dropped"}),  # done is gated by WP3, not checked here
    "blocked": frozenset({"todo", "dropped"}),
    "done": frozenset({"todo"}),
    "dropped": frozenset(),  # terminal
}

MILESTONE_TRANSITIONS: Mapping[MilestoneStatus, frozenset[MilestoneStatus]] = {
    "planned": frozenset({"in-progress", "blocked", "dropped"}),
    "in-progress": frozenset({"done", "blocked", "planned", "dropped"}),  # done is gated by WP3
    "blocked": frozenset({"planned", "in-progress", "dropped"}),
    "done": frozenset({"in-progress"}),
    "dropped": frozenset(),  # terminal
}


def _check_transition(
    entity: str,
    table: Mapping[str, frozenset[str]],
    current: str,
    requested: str,
    entity_id: str,
) -> None:
    # An unknown status is an invalid argument that slipped past the boundary, so it fails loudly here.
    if current not in table:
        raise ValueError(f"unknown {entity} status {current!r}")
    if requested not in table:
        raise ValueError(f"unknown {entity} status {requested!r}")
    if requested not in table[current]:
        raise StoreError(
            "illegal_transition",
            f"{entity} {entity_id} cannot move from {current!r} to {requested!r}",
            retryable=False,
            details={"entity": entity, "id": entity_id, "from": current, "to": requested},
        )


def check_wp_transition(current: WpStatus, requested: WpStatus, *, id_: str) -> None:
    """Return None when the WP move is in WP_TRANSITIONS; raise StoreError illegal_transition otherwise.

    id_ is the WP ID, placed in the error details. Gates for a move to done are not evaluated here.
    """
    _check_transition("wp", WP_TRANSITIONS, current, requested, id_)


def check_milestone_transition(current: MilestoneStatus, requested: MilestoneStatus, *, id_: str) -> None:
    """Return None when the milestone move is in MILESTONE_TRANSITIONS; raise illegal_transition otherwise.

    id_ is the milestone ID, placed in the error details. Gates for a move to done are not evaluated here.
    """
    _check_transition("milestone", MILESTONE_TRANSITIONS, current, requested, id_)


# ---------------------------------------------------------------------------
# Dependency DAG checks (WP2). Pure functions over an adjacency mapping; the caller supplies every edge and
# the set of known IDs, and nothing here touches the store. An edge (source, target) means source depends on
# target, so target must be done first. Adjacency values are read more than once, so pass lists or sets,
# not one-shot iterators.

DependencyEdge = tuple[str, str]
DependencyEntity = Literal["milestone", "wp"]
Adjacency = Mapping[str, Iterable[str]]


def _find_path(edges: Adjacency, start: str, goal: str) -> list[str] | None:
    """Return a shortest path start..goal (both ends included) along edges, or None when goal is unreachable.

    start equal to goal yields [start], which is how a self-edge is detected as a cycle.
    """
    parent: dict[str, str | None] = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        if node == goal:
            path: list[str] = []
            current: str | None = node
            while current is not None:
                path.append(current)
                current = parent[current]
            return path[::-1]
        for nxt in edges.get(node, ()):
            if nxt not in parent:
                parent[nxt] = node
                queue.append(nxt)
    return None


def check_no_cycle(edges: Adjacency, new_edge: DependencyEdge, *, edge_kind: DependencyEntity) -> None:
    """Return None when adding new_edge keeps the graph acyclic; raise dependency_cycle otherwise.

    new_edge is (source, target). Adding it closes a cycle exactly when source is reachable from target over
    the existing edges. A self-edge (source == target) is a cycle of length one. The cycle in details starts
    and ends with source and follows dependency direction: [source, target, ..., source].
    """
    source, target = new_edge
    path = _find_path(edges, target, source)
    if path is None:
        return
    cycle = [source, *path]
    raise StoreError(
        "dependency_cycle",
        f"{edge_kind} dependency {source} -> {target} would create a cycle",
        retryable=False,
        details={"edge": edge_kind, "cycle": cycle},
    )


def check_edge_endpoints(
    new_edge: DependencyEdge, *, entity: DependencyEntity, known_ids: Set[str]
) -> None:
    """Return None when both endpoints of new_edge are in known_ids; raise unknown_id otherwise.

    The source is the entity whose dependency list changes, so a missing source is reported with role
    "target" (the catalogue's name for the entity being edited). A missing target is reported with role
    "dependency". The source is checked first. Run this before check_no_cycle, because the catalogue
    orders unknown_id ahead of dependency_cycle.
    """
    source, target = new_edge
    if source not in known_ids:
        raise _unknown_endpoint(entity, source, "target")
    if target not in known_ids:
        raise _unknown_endpoint(entity, target, "dependency")


def _unknown_endpoint(entity: DependencyEntity, id_: str, role: str) -> StoreError:
    return StoreError(
        "unknown_id",
        f"{entity} {id_!r} does not exist",
        retryable=False,
        details={"entity": entity, "id": id_, "role": role},
    )


def topological_order(edges: Adjacency, *, edge_kind: DependencyEntity) -> list[str]:
    """Return all nodes with every node placed after the nodes it depends on (dependencies first).

    Nodes are the keys of edges plus every target reachable from them. Ties follow the mapping's key order, so
    the result is deterministic. A cyclic graph raises dependency_cycle with one cycle, in the same format as
    check_no_cycle. Iterative, so a long chain cannot exhaust the recursion limit.
    """
    order: list[str] = []
    state: dict[str, int] = {}  # absent: unvisited; 1: on the current DFS path; 2: finished
    for root in edges:
        if root in state:
            continue
        state[root] = 1
        stack: list[tuple[str, Iterator[str]]] = [(root, iter(edges.get(root, ())))]
        while stack:
            node, children = stack[-1]
            for child in children:
                child_state = state.get(child)
                if child_state == 1:
                    on_path = [name for name, _ in stack]
                    cycle = [*on_path[on_path.index(child) :], child]
                    raise StoreError(
                        "dependency_cycle",
                        f"{edge_kind} dependencies form a cycle through {child}",
                        retryable=False,
                        details={"edge": edge_kind, "cycle": cycle},
                    )
                if child_state is None:
                    state[child] = 1
                    stack.append((child, iter(edges.get(child, ()))))
                    break
            else:
                stack.pop()
                state[node] = 2
                order.append(node)
    return order


# ---------------------------------------------------------------------------
# Completion gates and caveat transition (WP3). Pure: the caller reads the statuses and caveat IDs and passes
# them in. A gate returns None when it passes and raises gate_failed listing every failed condition in catalogue
# order (docs/roadmap-mcp-errors-caveats.md sections 1.4 and 3). The caller runs check_wp_transition or
# check_milestone_transition for the move to done first; the gates do not repeat the table check. Risk and note
# caveats never fail a gate, so callers pass only open blocker IDs.

_CAVEAT_STATES: frozenset[str] = frozenset({"open", "resolved"})
_CAVEAT_KINDS: frozenset[str] = frozenset({"blocker", "risk", "note"})


def _raise_if_gate_failed(entity_id: str, failed: list[dict[str, object]]) -> None:
    if not failed:
        return
    raise StoreError(
        "gate_failed",
        f"{entity_id} cannot be done: {len(failed)} gate conditions failed",
        retryable=False,
        details={"id": entity_id, "failed": failed},
    )


def check_wp_done_gate(
    wp_id: str,
    dependency_statuses: Mapping[str, WpStatus],
    open_blocker_ids: Iterable[int],
) -> None:
    """Return None when WP wp_id may move to done; raise gate_failed listing each failed condition.

    dependency_statuses maps every WP in wp_id's depends_on set to its current status. Only "done" counts as met,
    so a dropped dependency fails the gate; a dependency missing from the mapping is the caller's error and is not
    guessed. open_blocker_ids are the IDs of the open blocker caveats on wp_id. The details carry one entry per
    failed condition: unmet_dependency, then open_blocker.
    """
    failed: list[dict[str, object]] = []
    unmet = [dep for dep, status in dependency_statuses.items() if status != "done"]
    if unmet:
        failed.append({"gate": "unmet_dependency", "ids": unmet})
    blockers = list(open_blocker_ids)
    if blockers:
        failed.append({"gate": "open_blocker", "ids": blockers})
    _raise_if_gate_failed(wp_id, failed)


def check_milestone_done_gate(
    milestone_id: str,
    dependency_statuses: Mapping[str, MilestoneStatus],
    wp_statuses: Mapping[str, WpStatus],
    open_blocker_ids: Iterable[int],
) -> None:
    """Return None when milestone milestone_id may move to done; raise gate_failed listing each failed condition.

    wp_statuses maps every WP of the milestone to its status. dependency_statuses maps every milestone in its
    milestone_dependency set to its status. open_blocker_ids are the IDs of open blocker caveats on the milestone
    itself; open blockers on its WPs are enforced by those WPs' own gates. The details carry one entry per failed
    condition, in order: no_done_work, incomplete_work, unmet_milestone_dependency, open_blocker.
    """
    failed: list[dict[str, object]] = []
    if "done" not in wp_statuses.values():
        failed.append({"gate": "no_done_work", "ids": []})
    incomplete = [wp for wp, status in wp_statuses.items() if status not in ("done", "dropped")]
    if incomplete:
        failed.append({"gate": "incomplete_work", "ids": incomplete})
    unmet = [dep for dep, status in dependency_statuses.items() if status != "done"]
    if unmet:
        failed.append({"gate": "unmet_milestone_dependency", "ids": unmet})
    blockers = list(open_blocker_ids)
    if blockers:
        failed.append({"gate": "open_blocker", "ids": blockers})
    _raise_if_gate_failed(milestone_id, failed)


def check_caveat_transition(
    caveat_id: int,
    *,
    current_state: CaveatState,
    requested_state: CaveatState,
    current_kind: CaveatKind,
    requested_kind: CaveatKind,
) -> None:
    """Return None when the caveat write is legal; raise illegal_transition when it is not.

    Only an open caveat accepts a write. A resolved caveat is terminal: reopening it, resolving it again, and
    changing its kind are all refused, with details from=current_state and to=requested_state. An open caveat may
    move to resolved, and its kind may change, in the same write. Attach a new caveat instead of reopening one,
    so resolved_revision keeps its meaning. Unknown states or kinds raise ValueError at this layer.
    """
    if current_state not in _CAVEAT_STATES or requested_state not in _CAVEAT_STATES:
        raise ValueError(f"unknown caveat state {current_state!r} -> {requested_state!r}")
    if current_kind not in _CAVEAT_KINDS or requested_kind not in _CAVEAT_KINDS:
        raise ValueError(f"unknown caveat kind {current_kind!r} -> {requested_kind!r}")
    if current_state == "resolved":
        raise StoreError(
            "illegal_transition",
            f"caveat {caveat_id} is resolved and cannot move to {requested_state!r} or change kind",
            retryable=False,
            details={
                "entity": "caveat",
                "id": caveat_id,
                "from": current_state,
                "to": requested_state,
            },
        )


# ---------------------------------------------------------------------------
# Ready-WP solver (WP4). Pure and read-only: it never changes status. A WP is ready when its status is "todo"
# (the only status that allows work) and every WP in its depends_on set is "done". Open caveats do not affect
# readiness (docs/roadmap-mcp-errors-caveats.md, "Readiness is unchanged").

_WP_ID_RE = re.compile(r"M(\d+)\.WP(\d+)")


def _wp_sort_key(wp_id: str) -> tuple[int, int]:
    # Ordering is by milestone seq, then WP seq, so that M1000 sorts after M999 rather than before it.
    match = _WP_ID_RE.fullmatch(wp_id)
    if match is None:
        raise ValueError(f"WP ID {wp_id!r} does not match M<n>.WP<n>")
    return int(match.group(1)), int(match.group(2))


def ready_wp_ids(wp_statuses: Mapping[str, WpStatus], depends_on: Adjacency) -> list[str]:
    """Return the IDs of ready WPs, sorted by milestone seq then WP seq.

    wp_statuses maps every WP to its current status. depends_on maps a WP to the WPs it depends on; a WP
    missing from it has no dependencies. A dependency that has no entry in wp_statuses is the caller's error
    and raises ValueError rather than being guessed. An unknown status also raises ValueError. Ready IDs
    that do not match M<n>.WP<n> raise ValueError when sorted.
    """
    ready: list[str] = []
    for wp_id, status in wp_statuses.items():
        if status not in WP_TRANSITIONS:
            raise ValueError(f"unknown wp status {status!r} for {wp_id!r}")
        if status != "todo":
            continue
        # Materialised once: the dependency list is read by both the existence check and the done check.
        deps = list(depends_on.get(wp_id, ()))
        for dep in deps:
            if dep not in wp_statuses:
                raise ValueError(f"wp {wp_id!r} depends on {dep!r}, which has no status")
        if all(wp_statuses[dep] == "done" for dep in deps):
            ready.append(wp_id)
    return sorted(ready, key=_wp_sort_key)


# ---------------------------------------------------------------------------
# L0-L3 projections (WP5). Pure and read-only: the caller reads the rows and edges and passes them in; nothing
# here writes, and building a projection never changes a revision or counter. Each level adds fields to the one
# below it and never removes or renames one (docs/roadmap-mcp-levels.md, "Principles").

ProjectionLevel = Literal["L0", "L1", "L2", "L3"]
_LEVEL_RANK: Mapping[str, int] = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


def build_projection(
    level: ProjectionLevel,
    *,
    revision: int,
    milestones: Sequence[Milestone],
    wps: Sequence[Wp],
    caveats: Sequence[Caveat],
    milestone_depends_on: Adjacency,
    wp_depends_on: Adjacency,
    include_ready: bool = False,
) -> dict[str, Any]:
    """Return the projection of the given state at level as a JSON-ready dict.

    Envelope: "level" (echoed), "revision" (as passed in), and "ready" when include_ready is True, computed by
    ready_wp_ids over wp_depends_on. L0 and L1 return flat "milestones" and "wps" lists. L2 and L3 return
    "milestones" only, each carrying its own "wps", so a WP appears only under its milestone.

    Ordering: milestones by seq; WPs by (milestone seq, WP seq), which is the milestone order followed by the WP's
    seq. Dependency lists are sorted the same way over their targets. Caveats are ordered by id.

    Raises ValueError for an unknown level, duplicate IDs, a WP whose milestone is missing, a caveat with
    not exactly one owner or an owner that is missing, or a dependency edge naming an unknown entity. Those are
    caller errors and are not repaired silently.
    """
    if level not in _LEVEL_RANK:
        raise ValueError(f"unknown projection level {level!r}")
    rank = _LEVEL_RANK[level]

    milestone_seq = {m.id: m.seq for m in milestones}
    wp_by_id = {w.id: w for w in wps}
    if len(milestone_seq) != len(milestones):
        raise ValueError("duplicate milestone ID in projection input")
    if len(wp_by_id) != len(wps):
        raise ValueError("duplicate WP ID in projection input")
    for w in wps:
        if w.milestone_id not in milestone_seq:
            raise ValueError(f"wp {w.id!r} belongs to unknown milestone {w.milestone_id!r}")
    _check_edges_known(milestone_depends_on, milestone_seq, "milestone")
    _check_edges_known(wp_depends_on, wp_by_id, "wp")

    def wp_order(wp_id: str) -> tuple[int, int]:
        w = wp_by_id[wp_id]
        return milestone_seq[w.milestone_id], w.seq

    ms_sorted = sorted(milestones, key=lambda m: m.seq)
    wps_sorted = sorted(wps, key=lambda w: wp_order(w.id))
    wps_of: dict[str, list[Wp]] = {m.id: [] for m in milestones}
    for w in wps_sorted:
        wps_of[w.milestone_id].append(w)

    ms_caveats: dict[str, list[Caveat]] = {m.id: [] for m in milestones}
    wp_caveats: dict[str, list[Caveat]] = {w.id: [] for w in wps}
    for c in sorted(caveats, key=lambda c: c.id):
        if (c.milestone_id is None) == (c.wp_id is None):
            raise ValueError(f"caveat {c.id} must name exactly one of milestone_id or wp_id")
        if c.wp_id is not None:
            if c.wp_id not in wp_caveats:
                raise ValueError(f"caveat {c.id} belongs to unknown wp {c.wp_id!r}")
            wp_caveats[c.wp_id].append(c)
        elif c.milestone_id is not None:
            if c.milestone_id not in ms_caveats:
                raise ValueError(f"caveat {c.id} belongs to unknown milestone {c.milestone_id!r}")
            ms_caveats[c.milestone_id].append(c)

    # Dependents are the reverse of the edges, so a WP's dependents are the WPs whose depends_on names it.
    ms_dependents: dict[str, set[str]] = {m.id: set() for m in milestones}
    for source, targets in milestone_depends_on.items():
        for target in targets:
            ms_dependents[target].add(source)
    wp_dependents: dict[str, set[str]] = {w.id: set() for w in wps}
    for source, targets in wp_depends_on.items():
        for target in targets:
            wp_dependents[target].add(source)

    def ms_deps(m_id: str) -> list[str]:
        return sorted(set(milestone_depends_on.get(m_id, ())), key=lambda t: milestone_seq[t])

    def wp_deps(wp_id: str) -> list[str]:
        return sorted(set(wp_depends_on.get(wp_id, ())), key=wp_order)

    def milestone_row(m: Milestone) -> dict[str, Any]:
        row: dict[str, Any] = {"id": m.id, "status": m.status}
        if rank >= 1:
            row["title"] = m.title
            row["mtype"] = m.mtype
            row["open_caveats"] = _count_open(ms_caveats[m.id])
        if rank >= 2:
            row["description"] = m.description
            row["depends_on"] = ms_deps(m.id)
            row["open_caveat_rows"] = _open_caveat_rows(ms_caveats[m.id])
            row["wps"] = [wp_row(w) for w in wps_of[m.id]]
        if rank >= 3:
            row["seq"] = m.seq
            row["id_series"] = m.id_series
            row["next_wp_seq"] = m.next_wp_seq
            row["updated_revision"] = m.updated_revision
            row["dependents"] = sorted(ms_dependents[m.id], key=lambda t: milestone_seq[t])
            row["caveats"] = [_caveat_row(c) for c in ms_caveats[m.id]]
        return row

    def wp_row(w: Wp) -> dict[str, Any]:
        row: dict[str, Any] = {"id": w.id, "status": w.status}
        if rank >= 1:
            row["title"] = w.title
            row["kind"] = w.kind
            row["depth"] = w.depth
            row["open_caveats"] = _count_open(wp_caveats[w.id])
        if rank >= 2:
            row["scope"] = w.scope
            row["calls"] = w.calls
            row["depends_on"] = wp_deps(w.id)
            row["open_caveat_rows"] = _open_caveat_rows(wp_caveats[w.id])
        if rank >= 3:
            row["milestone_id"] = w.milestone_id
            row["seq"] = w.seq
            row["updated_revision"] = w.updated_revision
            row["dependents"] = sorted(wp_dependents[w.id], key=wp_order)
            row["caveats"] = [_caveat_row(c) for c in wp_caveats[w.id]]
        return row

    out: dict[str, Any] = {"level": level, "revision": revision}
    if include_ready:
        out["ready"] = ready_wp_ids({w.id: w.status for w in wps}, wp_depends_on)
    out["milestones"] = [milestone_row(m) for m in ms_sorted]
    if rank < 2:
        out["wps"] = [wp_row(w) for w in wps_sorted]
    return out


def _check_edges_known(adjacency: Adjacency, known: Mapping[str, object], entity: str) -> None:
    for source, targets in adjacency.items():
        for target in targets:
            if source not in known or target not in known:
                raise ValueError(f"{entity} dependency {source!r} -> {target!r} names an unknown {entity}")


def _count_open(caveats: Iterable[Caveat]) -> int:
    return sum(1 for c in caveats if c.state == "open")


def _open_caveat_rows(caveats: Iterable[Caveat]) -> list[dict[str, Any]]:
    return [
        {"id": c.id, "kind": c.kind, "text": c.text, "state": c.state}
        for c in caveats
        if c.state == "open"
    ]


def _caveat_row(c: Caveat) -> dict[str, Any]:
    # L3 only: every caveat, with revisions. resolved_revision is None while the caveat is open.
    return {
        "id": c.id,
        "kind": c.kind,
        "text": c.text,
        "state": c.state,
        "created_revision": c.created_revision,
        "resolved_revision": c.resolved_revision,
    }
