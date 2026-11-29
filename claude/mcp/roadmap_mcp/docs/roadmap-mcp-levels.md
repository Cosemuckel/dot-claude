# Roadmap MCP projection levels (L0 to L3)

Status: contract for milestone M1, work package WP3. Read-only projections of the store. The engine (M3) builds them; the server (M4) returns them; the exporter (M5) reads L3 content.

Companion documents: `docs/roadmap-mcp-architecture.md` (tool surface, data flow), `docs/roadmap-mcp-schema.md` (tables and columns), `mcp/schema.sql` (DDL, authoritative for column names), `docs/roadmap-mcp-errors-caveats.md` (WP4: caveat states, gate outcomes, error codes).

## Principles

- A level is a field set and an ordering over the same state. Going up a level adds fields; it never removes or renames one.
- Every projection is read-only. Building one never changes `roadmap_state.revision` or `id_counter`.
- Every response carries the envelope below, whatever the level.
- Source of every field is a column of the named table in `docs/roadmap-mcp-schema.md`. Derived values are marked `derived`.

## Envelope (all levels, all tools)

| Field | Source | Notes |
|---|---|---|
| `level` | request | `L0`, `L1`, `L2`, or `L3`, echoed back. |
| `revision` | `roadmap_state.revision` | Callers compare it to detect change. |
| `ready` | derived (ready-WP solver) | Ready WP IDs. Present in `roadmap_poll` at every level; other tools omit it. |
| `gate` | write tools only | Gate outcome for `roadmap_status`, defined by `docs/roadmap-mcp-errors-caveats.md`. Not a projection field. |

## Level definitions

Field names are the column names in `schema.sql`. `milestone.description` is the milestone scope text (the legacy "scope" column); the schema has no separate milestone scope column.

### L0 (smallest: state only)

Purpose: change detection and status dashboards.

- Milestone row: `id`, `status`.
- WP row: `id`, `status`.
- Caveats: none.
- Dependencies: none.
- Layout: flat. Milestones and WPs are returned as two lists, `milestones` and `wps`, not nested.
- Ordering: milestones by `milestone.seq` ascending; WPs by `wp.milestone_id` then `wp.seq` ascending.

### L1 (summary: default for overview reads)

Purpose: what exists and where it stands, without scope text or dependency edges.

- Milestone row: L0 fields plus `title`, `mtype`, and `open_caveats` (derived: count of `caveat` rows with `state = 'open'` for this milestone).
- WP row: L0 fields plus `title`, `kind`, `depth`, and `open_caveats` (derived: count of `caveat` rows with `state = 'open'` for this WP).
- Dependencies: none.
- Layout: flat, as L0.
- Ordering: as L0.
- Dropped rows are included, with `status = 'dropped'`, so IDs stay visible.

### L2 (plan view: default for planning and implementation)

Purpose: enough to plan or implement one WP or milestone, including its scope and dependencies.

- Milestone row: L1 fields plus `description`, `depends_on` (IDs from `milestone_dependency.depends_on_id` where `milestone_id` matches; sorted by milestone `seq`), `open_caveat_rows` (the open `caveat` rows for the milestone, each `id`, `kind`, `text`, and `state`; ordered by `id` ascending), and `wps`.
- WP row (nested under `wps` of its milestone): `id`, `title`, `kind`, `depth`, `status`, `scope`, `calls`, `depends_on` (IDs from `wp_dependency.depends_on_id` where `wp_id` matches; sorted by WP `seq`), `open_caveat_rows` (the open `caveat` rows, each `id`, `kind`, `text`, and `state`; ordered by `id` ascending).
- Layout: nested. Each milestone carries its WPs in `wps`. WPs of a milestone are listed only under that milestone.
- Ordering: milestones by `seq` ascending; WPs by `seq` ascending; `depends_on` by `seq` ascending; `open_caveat_rows` by `id` ascending.
- Cross-milestone WP dependencies appear as IDs in `depends_on`; the target WP is not expanded.

### L3 (full: complete record, used for audit and export)

Purpose: everything stored, enough to reconstruct the state for export, audit, or round-trip checks.

- Milestone row: L2 fields plus `seq`, `id_series`, `mtype`, `next_wp_seq`, `updated_revision`, `dependents` (derived: `milestone_dependency.milestone_id` where `depends_on_id` matches), and `caveats` (every `caveat` row for the milestone).
- WP row: L2 fields plus `milestone_id`, `seq`, `updated_revision`, `dependents` (derived: `wp_dependency.wp_id` where `depends_on_id` matches), and `caveats` (every `caveat` row for the WP).
- Caveat row (in `caveats`, L3 only; the `open_caveat_rows` entries at L2 carry the first four fields): `id`, `kind`, `text`, `state`, `created_revision`, `resolved_revision` (null while open).
- Dropped WPs and milestones are included with their status.
- Layout: nested, as L2.
- Ordering: as L2; `caveats` by `id` ascending; `dependents` by `seq` ascending.

## Ordering summary

| Level | Milestones | WPs | Caveats | Dependency lists |
|---|---|---|---|---|
| L0 | `seq` asc | `milestone_id`, `seq` asc | none | none |
| L1 | `seq` asc | `milestone_id`, `seq` asc | counts only | none |
| L2 | `seq` asc | nested, `seq` asc | `open_caveat_rows` (open only), `id` asc | `depends_on` sorted |
| L3 | `seq` asc | nested, `seq` asc | `caveats` (all states), `id` asc | `depends_on` and `dependents` sorted |

The `ready` list (envelope) is sorted by milestone `seq` then WP `seq`, at every level.

## Mapping to the tools

Architecture (`docs/roadmap-mcp-architecture.md`) fixes the tool names. The `level` argument is defined here; the filter arguments of `roadmap_query` are defined by the server tool schema (M4) and are not repeated here.

| Tool | Kind | Level behaviour |
|---|---|---|
| `roadmap_poll` | read | Returns the envelope (`revision`, `ready`) and the projection at the requested `level`. Callers use it to detect change; `revision` is the value to compare. |
| `roadmap_query` | read | Returns the rows matching its filters at the requested `level`. |
| `roadmap_status` | write | Returns the changed row at the requested `level`, plus the `gate` outcome. Gate failure returns the error without a change (see the errors document). |
| `roadmap_add`, `roadmap_plan`, `roadmap_caveat` | write | Return the affected rows at the requested `level`. |

If `level` is omitted, the server uses `L1`. An unknown level value is a validation error at the server boundary (error code defined in the errors document), not a silent fallback.

## Default level by role

| Role | Default `level` | Reason |
|---|---|---|
| Orchestrator (`mark` operations, change detection) | `L0` | Only `revision` and statuses are needed. |
| Planner (`planning-lead`: add, plan) | `L2` for the milestone being planned; `L1` for the overview | Planning needs scope, depth, calls, and dependency edges. |
| Implementer (`implementation-lead`) | `L1` for `roadmap_poll` to find ready WPs; `L2` for the assigned WP | Implementation needs the WP scope, its `depends_on`, and open caveats. |
| Auditor or exporter | `L3` | Needs the complete record, including resolved caveats and `dependents`. |

`L3` is never the default for a general read. A caller requests it explicitly.
