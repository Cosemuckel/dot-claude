# Roadmap MCP SQLite schema contract

Status: contract for milestone M1, work package WP2. The DDL is `mcp/schema.sql` (schema version 1). The store module (M2) implements the migration runner, and the engine (M3) enforces the rules marked "engine" below.

Companion documents: `docs/roadmap-mcp-architecture.md` (modules, concurrency model), `docs/roadmap-mcp-errors-caveats.md` (WP4, caveat states, gates, error codes), `docs/roadmap-mcp-levels.md` (WP3, projections).

## Conventions

- Engine: SQLite through the Python standard library `sqlite3`. The DDL uses only features available in that module: no generated columns, no `STRICT` tables, no `RETURNING`.
- Status and kind values are closed sets enforced by `CHECK` constraints. Adding a value is a migration.
- Revision stamping is per table, with every value taken from `roadmap_state.revision` in the same transaction: rows of `milestone` and `wp` carry `updated_revision`; caveat rows carry `created_revision` and `resolved_revision`; a dependency edit (a `milestone_dependency` or `wp_dependency` change) bumps `updated_revision` on the dependent milestone or WP row, so `roadmap_poll` sees it; `id_counter` is internal bookkeeping and is not polled; `roadmap_state` holds the revision itself. This lets `roadmap_poll` and callers see what changed since a revision.
- Rows are not deleted in normal operation. A dropped milestone or WP keeps its row and its ID; `status = 'dropped'` records the decision. Foreign keys use `ON DELETE RESTRICT` so an accidental delete fails loudly.

## Connection pragmas (store, not DDL)

The store sets these on every connection. They are not in `schema.sql` because `journal_mode` cannot change inside a transaction and the others are per connection.

| Pragma | Value | Reason |
|---|---|---|
| `journal_mode` | `WAL` | Readers do not block the single writer (architecture, concurrency model). |
| `busy_timeout` | set by store | A writer that cannot get the lock returns the busy error. |
| `foreign_keys` | `ON` | SQLite does not enforce foreign keys unless this is set per connection. |

The database and its `-wal` and `-shm` files must be on a local disk.

## Tables

| Table | Purpose | Key | Notable constraints |
|---|---|---|---|
| `roadmap_state` | Singleton state revision for `roadmap_poll`. | `id = 1` | `revision >= 0`. Seeded with one row, revision 0. Incremented once per committed write transaction. |
| `id_counter` | Next value for each milestone ID series. | `series` | `series` in `milestone_short` (1..999) or `milestone_long` (1000 and up, unbounded). `next_value <= max_value + 1`. Seeded: short starts at 1, max 999; long starts at 1000. |
| `milestone` | Milestones (`M1`, `M1000`, ...). | `id`, unique `seq` | `id = 'M' || seq`. `seq` must fall in its `id_series` range. `mtype` in `build`, `audit`. `status` in `planned`, `in-progress`, `done`, `blocked`, `dropped`. `next_wp_seq` is the WP counter for this milestone. |
| `wp` | Work packages (`M1.WP2`). | `id`, unique `(milestone_id, seq)` | `id = milestone_id || '.WP' || seq`. `title` 1 to 60 characters (legacy header `title<=60`). `kind` in `build`, `audit`, `review`. `depth` in `surface`, `full`. `status` in `todo`, `done`, `blocked`, `dropped`. `calls` nullable, non-negative. |
| `milestone_dependency` | Milestone DAG edges: `milestone_id` depends on `depends_on_id`. | `(milestone_id, depends_on_id)` | No self-edge. Both ends reference `milestone`. |
| `wp_dependency` | WP DAG edges: `wp_id` depends on `depends_on_id`. | `(wp_id, depends_on_id)` | No self-edge. Both ends reference `wp`. Cross-milestone edges are allowed. |
| `caveat` | Caveats attached to one milestone or one WP. | `id` (integer, rowid) | `kind` in `blocker`, `risk`, `note`. `text` is NOT NULL, 1 to 500 characters. Exactly one of `milestone_id` or `wp_id` is set. `state` in `open`, `resolved`. `resolved_revision` is set if and only if `state = 'resolved'`. `kind`, `text`, and the attachment rule follow `docs/roadmap-mcp-errors-caveats.md` (sections 1.1, 1.3, and 4). |

Indexes: reverse lookups on `milestone_dependency(depends_on_id)` and `wp_dependency(depends_on_id)`; lookups on `caveat(milestone_id)` and `caveat(wp_id)`. The `UNIQUE` constraints add their own indexes.

## ID series

| Series | Allocates | Counter row |
|---|---|---|
| Milestone short | `M1` to `M999` | `id_counter.series = 'milestone_short'`, max 999 |
| Milestone long | `M1000` and up | `id_counter.series = 'milestone_long'`, unbounded |
| WP | `<milestone>.WP<n>` | `milestone.next_wp_seq`, per milestone |

Rules:

- Milestone IDs are allocated from `id_counter.next_value` for the series. A milestone row stores its series in `id_series`, and the CHECK ties the number to that series.
- Allocation is engine work (M3) and must happen inside the same `BEGIN IMMEDIATE` transaction that inserts the row. Counter values are never reused, even after a drop.
- When `milestone_short` is exhausted, the engine allocates from `milestone_long`. The schema does not switch series automatically.
- The legacy importer (M5) sets `next_value` and `next_wp_seq` above the highest imported number so existing `M1..` and `M1000+` counters are preserved.

## Migration rule (`PRAGMA user_version`)

- The baseline is version 1: `schema.sql` creates every table above and ends with `PRAGMA user_version = 1`.
- The version is the number of applied steps. Step N takes the database from `user_version = N-1` to `N`.
- Each step runs in one `BEGIN IMMEDIATE` transaction that contains the step's DDL and DML and then sets `user_version` to N. If any statement fails, the whole step rolls back and `user_version` is unchanged. A step does not contain its own `BEGIN` or `COMMIT`.
- Migrations run under the same write lock as roadmap writes, so a migration cannot interleave with a write (architecture, concurrency model). The store does not migrate on open: callers call `connect()` and then `migrate()`.
- A database whose `user_version` is greater than the highest step the code knows is refused: every tool call is refused, reads included, and the database is not served in any mode (there is no read-only mode).
- Prefer additive steps (new tables, new nullable columns, new indexes). A destructive step (dropping or rewriting columns) needs its own review before it is written.
- A fresh database (`user_version = 0`) receives step 1 only, which is `schema.sql`.

## Mapping to the architecture

| Architecture item | Schema element |
|---|---|
| `store`: WAL and busy-timeout setup | Connection pragmas above (not DDL). |
| `store`: transactional `user_version` runner | Migration rule above; `schema.sql` is step 1. |
| `store`: atomic primitives (read rows, insert or update, run in `BEGIN IMMEDIATE`) | Tables and keys above. Every write touches `roadmap_state.revision` in the same transaction. |
| `engine`: ID series allocation | `id_counter`, `milestone.next_wp_seq`, and the `id` CHECK constraints. |
| `engine`: DAG validator (cycles, missing IDs) | `milestone_dependency` and `wp_dependency` store edges. Cycle detection is engine work; the schema only blocks self-edges and dangling IDs through foreign keys. |
| `engine`: completion gates and caveat interaction | `caveat` rows and their `state`. Gate rules are in the WP4 document. |
| `engine`: ready-WP solver | Read-only over `wp.status` and `wp_dependency`. |
| `engine`: projections (L0 to L3) | Read-only over all tables; contract in WP3. |
| `importer` / `exporter` | Import writes through the engine into these tables; the export renders them. |

## Verification scope

Acceptance for this WP is that `schema.sql` executes on an empty in-memory database and that every WP status and both milestone ID series can be stored. The integration and concurrency checks belong to M6.
