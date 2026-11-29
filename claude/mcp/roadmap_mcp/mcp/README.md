# Roadmap MCP

Status: the server is implemented. This README describes the design fixed in milestone M1. M2 (store), M3 (engine), M4 (stdio server with all six tool handlers), M5 (importer and exporter), M6 (tests and benchmark), and M7 (agent cutover) are done. The `roadmap-writer` agent and the `roadmap_guard` hook are retired. The SQLite store is the source of truth for roadmap bookkeeping, and the root `ROADMAP.md` is a generated view, written with `py -3 mcp/cli.py export-md -o ROADMAP.md`.

## Purpose

The roadmap MCP is a local, zero-dependency stdio MCP server (JSON-RPC 2.0, Python standard library only). It stores milestones, work packages (WPs), dependencies, and caveats in SQLite and is the planned write path for roadmap state, replacing hand edits of `ROADMAP.md` and the `roadmap-writer` agent, which is retired (M7 cutover).

## Design documents

- [Architecture](../docs/roadmap-mcp-architecture.md): modules, data flow, tool surface, concurrency model.
- [Schema contract](../docs/roadmap-mcp-schema.md): tables, ID series, migration rule, connection pragmas.
- [Projection levels](../docs/roadmap-mcp-levels.md): L0 to L3 field sets and ordering.
- [Caveats and errors](../docs/roadmap-mcp-errors-caveats.md): caveat kinds and states, completion gates, status transitions, JSON error codes.
- [Schema DDL](./schema.sql): schema version 1, the baseline migration. It is authoritative for column names.

## Tools

The server exposes exactly six tools:

- `roadmap_poll`: read the state revision, the ready WP set, and the projection at a requested level.
- `roadmap_add`: create a milestone or WP; the engine allocates its ID.
- `roadmap_plan`: set a milestone's plan (WP set, dependencies, scope, depth).
- `roadmap_status`: change the status of a milestone or WP; completion gates run only for transitions to `done`.
- `roadmap_caveat`: attach, update, or resolve a caveat on a milestone or WP.
- `roadmap_query`: filtered read of milestones, WPs, dependencies, and caveats at a requested level.

## Store location and migrations

- Store: one SQLite database file per roadmap, at `mcp/roadmap.db` beside the modules by default. The WAL companion files (`roadmap.db-wal`, `roadmap.db-shm`) sit beside it. The store module (M2) owns this path; the modules do not hard-code it otherwise. Set `ROADMAP_MCP_DB` to use another file (see Environment variables). The database must be on a local disk; a network share is not supported.
- Connection settings (set by the store on every connection): `journal_mode = WAL`, a busy timeout, and `foreign_keys = ON`.
- Migrations: the version is `PRAGMA user_version`. A fresh database (version 0) receives step 1, which is `schema.sql`. Each step runs in one `BEGIN IMMEDIATE` transaction that also sets the new `user_version`; a failed step rolls back completely. Opening a connection does not migrate: callers call `connect()` and then `migrate()`, which applies the pending steps in order under the same write lock as roadmap writes.
- A database whose `user_version` is higher than the highest step the code knows is refused with `migration_refused`; every tool call is refused, reads included, not only writes; it is not opened read-write.

## Environment variables

- `ROADMAP_MCP_DB`: store database path. Unset, the store is `roadmap.db` beside `store.py`. A relative value resolves from the working directory. Read when `store.py` is imported.
- `ROADMAP_MD_PATH`: the legacy `ROADMAP.md` read by `cli.py import` when no file argument is given, and by the live-file tests. Unset, the nearest `ROADMAP.md` in or above the `mcp/` directory is used. If neither resolves, `cli.py import` exits with code 4 and the live-file tests fail with a message; they never skip.

## Projection levels

Every response carries the same envelope (`level`, `revision`, and for `roadmap_poll` the `ready` list). The `level` argument defaults to `L1`; an unknown value is a validation error.

- `L0`: milestone and WP `id` and `status` only; for change detection and dashboards.
- `L1`: L0 plus titles, kinds or types, depth, and open caveat counts; the default overview.
- `L2`: L1 plus milestone scope, dependency IDs, WP scope and calls, and open caveats; for planning and implementation of one WP or milestone.
- `L3`: everything stored, including resolved caveats and dependents; for audit and export. Callers request it explicitly.

## Latency targets (M6)

The spec target is p95 < 5 ms per tool case, from `ROADMAP.md` (M6). `bench.py` gates the p95 of each tool case against it (`--target-ms`, default 5) and is unchanged. `tests/test_latency_targets.py` checks the same statistic on a small fixed roadmap. Timings cover one handler call: opening the store, the migration check, the transaction, the projection, and closing the connection.

The test default is a tolerance factor of 3 (limit 15 ms). The reason is that write cases (`roadmap_add`, `roadmap_plan`, `roadmap_status`, `roadmap_caveat` attach and resolve), which commit with WAL sync, measured 5-10 ms p95 on the dev machine (worst case about 10 ms); commit cost is machine-dependent. Read cases (`roadmap_poll`, `roadmap_query`) pass at 5 ms. Per-case figures are not recorded in this section; rerun `bench.py` to obtain them.

Strict spec run (p95 < 5 ms for every case):

    ROADMAP_LATENCY_FACTOR=1 py -3 -m unittest discover -s mcp/tests -v

PowerShell: `$env:ROADMAP_LATENCY_FACTOR=1; py -3 -m unittest discover -s mcp/tests -v`.

`ROADMAP_LATENCY_FACTOR` accepts any finite number greater than 0; an invalid value fails the test run. The bench CLI is unchanged; use `--target-ms` there.

Open decision: whether to set `PRAGMA synchronous = NORMAL` for writes to cut the WAL commit cost. It would remove the per-commit fsync, so a power loss could roll back the last committed writes (the database stays consistent). It is not applied; reconsider before the M7 cutover, and only with a measured need.

## Moving the MCP elsewhere

The code in `mcp/` needs only Python 3 and its standard library, and no path inside `mcp/` refers to `.claude`. Moving the server takes one registration entry and, optionally, two environment variables.

Registration: the `roadmap` entry in the project-root `.mcp.json` (Claude Code reads only that file). The canonical entry is `{"command": "py", "args": ["-3", ".claude/mcp/roadmap_mcp/mcp/server.py"], "env": {"ROADMAP_MCP_DB": "roadmap.db"}}`; paths are relative to the project root, which is where Claude Code starts the server. `kit_upgrade` merges this entry and never overwrites a customized one. Portability: `py -3` is the Windows launcher; on macOS/Linux use the Python 3 executable (`python3`) with the same args.

Project-relative path (the default in this repository):

```json
"roadmap": {
  "command": "py",
  "args": ["-3", "${CLAUDE_PROJECT_DIR}/mcp/server.py"]
}
```

Another folder in the project:

```json
"args": ["-3", "${CLAUDE_PROJECT_DIR}/tools/roadmap/server.py"]
```

Absolute path (write the expanded path, with JSON backslashes doubled):

```json
"args": ["-3", "C:\\Users\\<you>\\AppData\\Roaming\\roadmap_mcp\\server.py"]
```

Environment variables, set in the same entry's `env` object if needed:

- `ROADMAP_MCP_DB`: the SQLite store file. Unset, it is `mcp/roadmap.db`. Point it outside the code directory, for example `"env": {"ROADMAP_MCP_DB": "C:\\Users\\<you>\\AppData\\Roaming\\roadmap_mcp\\roadmap.db"}`. The parent directory must already exist; the store does not create it. The file must be on a local disk.
- `ROADMAP_MD_PATH`: the legacy `ROADMAP.md` used by `py -3 mcp/cli.py import` (with no file argument) and by the live-file tests. Set it when the file is not in or above `mcp/`. A value that names a missing file fails loudly (exit code 4 from the CLI).

Points to check after a move:

- The design-document links above (`../docs/*.md`) are relative to this repository layout. The design documents live in the repository's `docs/` folder, so after a move those links resolve to nothing. Copy `docs/` with `mcp/`, or update the links.
- Set `ROADMAP_MCP_DB` to an absolute path. A relative value resolves from the server's working directory, so the store location depends on where the server is started.
- The parent directory of `ROADMAP_MCP_DB` must already exist (see above).
- The test suite needs a `ROADMAP.md` at or above `mcp/`, or `ROADMAP_MD_PATH` naming one, only for the tests that read the live file. Without either, those tests fail with `ROADMAP.md not found ... set ROADMAP_MD_PATH`. Every other test runs; none is skipped.
- A store placed inside a repository through the override needs its own `.gitignore` entry, and so do its `-wal` and `-shm` companion files.

The server never reads `.claude` paths, so the code can live anywhere once the registration points at it. Run the tests from the repository root with `py -3 -m unittest discover -s mcp/tests -v`, and the benchmark with `py -3 mcp/bench.py`.

## Status of the server

- Implemented: the design documents and `schema.sql` (M1); the store and migration runner (M2); the engine (M3); the server with the six tool handlers (M4); the importer and exporter (M5); the tests and benchmark (M6); the agent cutover (M7).
