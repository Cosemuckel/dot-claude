# Roadmap MCP architecture

Status: design spec for milestone M1, work package WP1. The modules described here now exist: M2 store, M3 engine, M4 server with all six tool handlers, M5 importer and exporter; M6 tests and benchmark exist as well.

## Scope

The roadmap MCP is a local, zero-dependency Model Context Protocol server that stores the roadmap (milestones, work packages, dependencies, caveats) in SQLite and exposes it to agents over stdio. It replaces direct hand edits and the `roadmap-writer` agent as the write path for roadmap state (cutover and retirement in M7).

Out of scope for this document:

- Table and column definitions, `PRAGMA user_version` numbering, and `schema.sql`: `docs/roadmap-mcp-schema.md` and `mcp/schema.sql` (WP2).
- L0 to L3 projection contracts: `docs/roadmap-mcp-levels.md` (WP3).
- Caveat model and JSON error code catalogue: `docs/roadmap-mcp-errors-caveats.md` (WP4).
- Operator and user-facing usage: `mcp/README.md` (WP5).

Where this document names a field, error code, or level, the owning document above is authoritative.

## Modules

All modules live under `mcp/` (repository root, not under `.claude/`; no module depends on `.claude`). Dependencies point downward only: `server` and the adapters call `engine`; `engine` calls `store`; `store` calls only the standard library.

| Module | Responsibility | Must not |
|---|---|---|
| `store` (M2) | Opens SQLite connections with WAL and busy-timeout settings. Runs the transactional `user_version` migration runner. Provides atomic primitives: read rows, insert or update a row, and run a function inside one `BEGIN IMMEDIATE` transaction. Allocates the next value of an ID series inside the caller's write transaction, so the ID and the insert commit together. Owns no roadmap rules. | Validate roadmap semantics, choose which ID series an ID belongs to, apply series exhaustion policy, or format output. |
| `engine` (M3) | Pure domain logic over store primitives. Allocates ID series (milestone IDs such as `M1`, WP IDs such as `M1.WP1`, and the legacy `M1000+` counters). Runs the DAG validator (cycle and missing-dependency checks). Enforces completion gates. Runs the ready-WP solver. Builds L0 to L3 projections. Raises typed domain errors. | Open files, speak MCP, or parse `ROADMAP.md`. |
| `server` (M4) | Zero-dependency stdio MCP server (JSON-RPC 2.0 over stdin and stdout). Registers the six tools. Validates tool arguments at the boundary. Calls one engine operation per tool call. Maps domain and storage errors to the JSON error codes in the errors document. | Contain roadmap rules or issue SQL. |
| `importer` / `exporter` (M5) | Importer: parses the legacy root `ROADMAP.md` (milestone table, dependency matrix, WP tables, and the `<!-- ... -->` markers) into canonical JSON, then passes it through the engine validator and into the store. Preserves the existing `M1..` and `M1000+` counters. Exporter: renders store state as canonical JSON (interchange) or as Markdown in the legacy layout. | Write to the store without going through the engine validator. |

### Store

- One database file per roadmap. The store module (M2) owns the store path, `mcp/roadmap.db` by default (overridable with `ROADMAP_MCP_DB`); the other modules do not hard-code it.
- Each server process opens its own connection. Connections are short-lived per tool call or held for the process lifetime; either choice must keep the transaction rules in the concurrency section.
- Migrations are numbered by `PRAGMA user_version`. The runner applies every pending step in order, each inside a `BEGIN IMMEDIATE` transaction that also writes the new `user_version`. A database whose `user_version` is higher than the highest step the code knows is refused: every tool call is refused, reads included, and the database is not served in any mode.

### Engine

- **ID series.** The store allocates the next value of a series inside the same write transaction that inserts the row, so two writers cannot receive the same ID. The engine owns the series policy: which series an ID comes from (short `1..999` or long `1000+`) and the exhaustion rules. The store performs the increment and reports a missing or exhausted series as an error.
- **DAG validator.** Runs on every write that changes dependencies. A new edge that creates a cycle, or that points at an unknown ID, is rejected before any row changes.
- **Completion gates.** A status transition to done is rejected unless its gate conditions hold. The exact gate conditions and the caveat interaction are defined in `docs/roadmap-mcp-errors-caveats.md`.
- **Ready-WP solver.** A WP is ready when its status allows work and every WP in its `depends_on` set is done. The solver is a read; it never changes status.
- **Projections.** L0 to L3 are read-only views of the same state at increasing detail. Projection content is defined in `docs/roadmap-mcp-levels.md`.

### Server

- Transport: stdio only. No network listener, no HTTP, no third-party packages.
- Each tool call is one request and one response. The server holds no roadmap state between calls beyond the open connection.
- Argument validation happens at this boundary. Malformed input returns a JSON error and does not reach the engine.

### Importer and exporter

- Import is idempotent for an unchanged `ROADMAP.md`: importing the same file twice produces the same store state.
- Export followed by import must reproduce the same canonical JSON. Round-trip fidelity is verified in M6, not assumed here.
- The legacy `ROADMAP.md` remains readable during the transition. Writing it by hand stops being the write path at M7.

## Data flow

Write path (for example `roadmap_add` or `roadmap_status`):

1. The MCP client sends a `tools/call` request on stdin.
2. `server` validates the arguments and dispatches to one engine operation.
3. `engine` reads the current rows it needs through `store`, runs the DAG validator and gates, and computes the change.
4. `store` applies the change, the new IDs, and any caveat rows inside one `BEGIN IMMEDIATE` transaction. The commit either applies all of it or none of it.
5. `engine` builds the response projection at the requested level.
6. `server` writes the JSON result, or the mapped error, to stdout.

Read path (`roadmap_poll`, `roadmap_query`): steps 1, 2, 3 without a write transaction, then 5 and 6. Reads use a plain read transaction, which under WAL does not block writers.

Import path: `ROADMAP.md` -> `importer` parse -> canonical JSON -> `engine` validation -> `store` transaction.

Export path: `store` read -> `engine` projection -> `exporter` (canonical JSON or Markdown) -> caller.

## Tool surface

The server exposes exactly six tools. Each name below is the MCP tool name.

| Tool | Kind | Purpose | Main effect |
|---|---|---|---|
| `roadmap_poll` | read | Return the current roadmap state at a requested level, the ready WP set, and a state revision that callers compare to detect change. | Reads only. |
| `roadmap_add` | write | Create a milestone or a WP. The engine allocates its ID. | Inserts a row; rejected if the dependency edges fail the DAG validator. |
| `roadmap_plan` | write | Set the plan for a milestone (its WP set, dependencies, scope, and depth), the equivalent of the legacy "plan Mn" operation. | Updates plan fields; DAG validator applies. |
| `roadmap_status` | write | Change the status of a milestone or WP. | Applies only if the transition is allowed and any completion gate passes; the response reports the gate outcome. |
| `roadmap_caveat` | write | Attach, update, or resolve a caveat on a milestone or WP. | Inserts or updates caveat rows; caveats surface in projections and gate results. |
| `roadmap_query` | read | Filtered read of milestones, WPs, dependencies, and caveats at a requested level. | Reads only. |

Argument and result schemas, the level names, and the error codes are defined by the owning documents listed under Scope. This document fixes only the tool names, their read or write kind, and their responsibility.

Rules that apply to every tool:

- A write tool either commits its full effect or returns an error with no partial change.
- Every tool response, success or error, is JSON.
- Read tools never change state, including the ID counters.

## Concurrency model

- **Journal mode.** The database runs in WAL mode. Readers do not block the single writer, and the writer does not block readers.
- **Single writer.** Every write runs inside `BEGIN IMMEDIATE`, which takes the write lock at transaction start. Two writers serialize; there is no lost-update path from read-modify-write because the read happens under the lock.
- **Busy handling.** Connections set a busy timeout. A writer that cannot get the lock within the timeout returns a busy error from the error catalogue. The server does not retry silently and does not block indefinitely.
- **Connections.** Each process owns its connections. Processes share the database file only through SQLite's locking; no in-process cache is shared across processes, so the store is the single source of truth.
- **Local disk requirement.** WAL needs the database and its `-wal` and `-shm` files on a local filesystem. A network share is not a supported location.
- **Migrations** run under the same write lock as any other write, so a migration cannot interleave with a roadmap write.
- **Performance.** Concurrent-write correctness and sub-5ms latency targets are verified in M6. This document makes no measured latency claim.

## Dependencies on other M1 work packages

| WP | Document or file | Consumed here as |
|---|---|---|
| WP2 | `docs/roadmap-mcp-schema.md`, `mcp/schema.sql` | Table layout and `user_version` steps used by `store`. |
| WP3 | `docs/roadmap-mcp-levels.md` | Projection content used by `engine` and returned by the tools. |
| WP4 | `docs/roadmap-mcp-errors-caveats.md` | Gate rules, caveat model, and JSON error codes used by `engine` and `server`. |
| WP5 | `mcp/README.md` | Database location and operator usage. |

## Milestone mapping

| Module or behaviour | Milestone |
|---|---|
| `store`, migrations, WAL setup | M2 |
| `engine`: ID series, DAG validator, gates, ready solver, projections | M3 |
| `server` and the six tools | M4 |
| `importer`, `exporter`, JSON interchange | M5 |
| Concurrency tests, round-trip tests, latency benchmark | M6 |
| Registration in `.claude` config, agent cutover, retirement of `roadmap-writer` and `roadmap_guard.py` | M7 |
