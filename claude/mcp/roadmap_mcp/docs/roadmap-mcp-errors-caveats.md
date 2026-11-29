# Roadmap MCP caveat model and JSON error code catalogue

Status: contract for milestone M1, work package WP4. Authoritative for caveat kinds, caveat states, status transitions, completion gates, and error codes. Implemented by the engine (M3) and the server (M4).

Companion documents: `docs/roadmap-mcp-architecture.md` (modules, concurrency), `docs/roadmap-mcp-schema.md` (tables, `user_version`), `docs/roadmap-mcp-levels.md` (WP3, how caveats appear in L0 to L3 projections).

The schema's `caveat` table provides `kind`, `text`, `state`, `resolved_revision`, and exactly one of `milestone_id` or `wp_id`, with the CHECK constraints in schema.sql (exactly-one-owner CHECK at about line 86, described in section 1.3; kind and text CHECKs in section 4). The engine (M3) enforces that `kind` changes only while the caveat is `open` (section 1.1); see "Schema status" at the end.

## 1. Caveat model

### 1.1 Kinds

| Kind | Meaning | Effect while `open` |
|---|---|---|
| `blocker` | Work on the entity cannot be declared done until the caveat is resolved. | Blocks the `done` transition of the entity it is attached to (gate condition `open_blocker`). |
| `risk` | A known hazard that is accepted for now. | No block. Reported as a warning in the gate outcome and in projections. |
| `note` | Context for readers, such as an assumption or a pointer. | No gate effect. Shown in projections only. |

The kind is set when the caveat is attached. It can change only while the caveat is `open`.

### 1.2 States

| State | Meaning | Set by |
|---|---|---|
| `open` | The caveat applies. | Attach (`roadmap_caveat`). |
| `resolved` | The caveat no longer applies. `resolved_revision` holds the state revision of the resolving write. | Resolve (`roadmap_caveat`). |

Allowed transitions:

- `open` to `resolved`: allowed.
- `resolved` to `open`: not allowed. Attach a new caveat instead, so `resolved_revision` keeps its meaning.
- Resolving an already resolved caveat: rejected with `illegal_transition`.
- A resolved caveat keeps its row, `kind`, and `text`. Caveats are never deleted.

### 1.3 Attachment

- A caveat attaches to exactly one entity: a milestone (`milestone_id` set, `wp_id` NULL) or a WP (`wp_id` set, `milestone_id` NULL). The schema CHECK enforces this.
- To express the same concern on a milestone and on one of its WPs, attach two caveats.
- Dependencies are not caveats. A dependency is an edge; a caveat is a note or a condition on one entity.
- A caveat may be attached to a `dropped` entity. It has no gate effect there, because a dropped entity is never completed.

### 1.4 Effect on completion gates

Gates are evaluated only when a status transition to `done` is requested. No other transition runs a gate. The result is reported in the `roadmap_status` response.

**WP to `done`** passes only if every condition holds:

| Condition | Gate name | Failure detail |
|---|---|---|
| The transition is legal (section 2). | `illegal_transition` error, not a gate | n/a |
| Every WP in the WP's `depends_on` set has status `done`. A `dropped` dependency does not count as done. | `unmet_dependency` | IDs of the unmet dependencies |
| The WP has no open `blocker` caveat. | `open_blocker` | IDs of the open blocker caveats |

**Milestone to `done`** passes only if every condition holds:

| Condition | Gate name | Failure detail |
|---|---|---|
| At least one WP of the milestone has status `done`. | `no_done_work` | none |
| Every WP of the milestone has status `done` or `dropped`. | `incomplete_work` | IDs of the WPs that are neither |
| Every milestone in its `milestone_dependency` set has status `done`. | `unmet_milestone_dependency` | IDs of the unmet milestones |
| The milestone has no open `blocker` caveat. | `open_blocker` | IDs of the open blocker caveats |

Open blocker caveats on a milestone's WPs do not gate the milestone directly. Those WPs must already be `done` for `incomplete_work` to pass, and their own gates enforce their caveats.

**Open `risk` and `note` caveats never fail a gate.** A passing transition returns them as `warnings` in the gate outcome.

**Failure behavior.** A failed gate leaves the status unchanged and writes nothing. The response is the `gate_failed` error (section 3), which lists every failed condition, not just the first.

**Gate outcome on success** has this shape, where `warnings` may be empty:

```json
{"ok": true, "gate": {"result": "pass", "warnings": [{"caveat_id": 7, "kind": "risk"}]}}
```

**Readiness is unchanged.** The ready-WP solver follows the architecture definition: status allows work (`todo`) and every `depends_on` WP is `done`. Caveats do not remove a WP from the ready set. A ready WP with an open blocker can be picked up but cannot be completed until the blocker is resolved.

**Dropped dependencies.** A `dropped` WP in another WP's `depends_on` set can never be `done`, so the dependent WP cannot pass its gate. The engine does not remove the edge. The operator removes it with `roadmap_plan`.

## 2. Status transitions

The engine checks these tables before any gate. A transition not listed is rejected with `illegal_transition`. Setting the status it already has is also `illegal_transition`.

WP (`todo`, `done`, `blocked`, `dropped`):

| From | Allowed to |
|---|---|
| `todo` | `done` (gated), `blocked`, `dropped` |
| `blocked` | `todo`, `dropped` |
| `done` | `todo` (reopen) |
| `dropped` | none (terminal; add a new WP instead) |

Milestone (`planned`, `in-progress`, `done`, `blocked`, `dropped`):

| From | Allowed to |
|---|---|
| `planned` | `in-progress`, `blocked`, `dropped` |
| `in-progress` | `done` (gated), `blocked`, `planned`, `dropped` |
| `blocked` | `planned`, `in-progress`, `dropped` |
| `done` | `in-progress` (reopen) |
| `dropped` | none (terminal) |

A `blocked` status is set by a person or agent and is separate from caveats. Neither one implies the other.

## 3. JSON error catalogue

### 3.1 Envelope

Every error response is a JSON object with this shape:

```json
{"ok": false, "error": {"code": "<code>", "message": "<human text>", "retryable": false, "details": {}}}
```

- `code` is the stable identifier. Callers branch on it.
- `message` is for people. Callers must not parse it.
- `retryable` is `true` only when repeating the identical call can succeed without any other change (section 3.2, `database_busy`).
- `details` is always an object, possibly empty. Its keys are listed per code below. Keys may be added within the same schema version; existing keys are not renamed or removed.

### 3.2 Codes

Checks run in this order, and the first failing check determines the code: `invalid_input` and `unknown_tool` (boundary), `unknown_id`, `dependency_cycle`, `illegal_transition`, `gate_failed`, then storage (`migration_refused`, `database_busy`, `storage_error`). `internal_error` applies only when none of these describes the failure.

| Code | Trigger | `retryable` | `details` keys |
|---|---|---|---|
| `invalid_input` | An argument fails boundary validation: a required field is missing; a value has the wrong JSON type; an unknown argument name is present; a WP title is not 1 to 60 characters; a milestone title is empty; `mtype`, `kind`, `depth`, `status`, or caveat `kind`/`state` is outside its closed set; a `level` is not `L0`, `L1`, `L2`, or `L3`; `calls` is negative; caveat `text` is not 1 to 500 characters; a value is not a valid ID string. Malformed JSON-RPC framing is reported by the JSON-RPC layer, not by this code. Never reaches the engine. | false | `field` (argument name), `reason` (short text) |
| `unknown_tool` | A `tools/call` names a tool other than the six roadmap tools. | false | `tool` |
| `unknown_id` | An ID argument does not exist in the store. Covers the target entity, a dependency target, and a caveat ID for resolve. | false | `entity` (`milestone`, `wp`, or `caveat`), `id`, `role` (`target`, `dependency`, or `caveat`) |
| `dependency_cycle` | A new milestone or WP edge would create a cycle. A self-edge counts as a cycle of length one. Rejected before any row changes. | false | `edge` (`milestone` or `wp`), `cycle` (ordered list of IDs; first and last are equal) |
| `illegal_transition` | A status change is not in the table in section 2, the status is unchanged, or a caveat is resolved while already `resolved`. | false | `entity` (`milestone`, `wp`, or `caveat`), `id`, `from`, `to` (for caveats, `from` is the state and `to` is `resolved`) |
| `gate_failed` | A transition to `done` fails at least one gate condition (section 1.4). The status is unchanged. | false, until the failed conditions change | `id`, `failed` (list of `{ "gate": <gate name>, "ids": [...] }`, one entry per failed condition) |
| `migration_refused` | The database has `PRAGMA user_version` greater than the highest step the code knows. The store does not open the database read-write. This spec also refuses reads: the server returns this error for every tool call and does not serve the database in any mode. | false (retry after upgrading the code) | `database_version`, `supported_version` |
| `database_busy` | The writer could not get the write lock within the busy timeout, or the database is held locked by another connection (`SQLITE_BUSY` or `SQLITE_LOCKED`). Applies to writes, migrations, and reads that are blocked. No row changed. The server does not retry silently. | true | `operation` (`read`, `write`, or `migration`), `timeout_ms` |
| `storage_error` | Any other SQLite or filesystem error, including I/O errors, disk full, read-only media, and a database on a network share. The transaction is rolled back. | false | `sqlite_code` (SQLite error name, no SQL text) |
| `internal_error` | An unexpected exception in the engine or server that no other code describes. The transaction is rolled back, the error is written to stderr, and the response carries no stack trace. | false | none |

### 3.3 Examples

Gate failure on a WP:

```json
{"ok": false, "error": {"code": "gate_failed", "message": "M1.WP3 cannot be done: 2 gate conditions failed", "retryable": false, "details": {"id": "M1.WP3", "failed": [{"gate": "unmet_dependency", "ids": ["M1.WP2"]}, {"gate": "open_blocker", "ids": [7]}]}}}
```

Migration refused:

```json
{"ok": false, "error": {"code": "migration_refused", "message": "database schema version 3 is newer than supported version 2", "retryable": false, "details": {"database_version": 3, "supported_version": 2}}}
```

Busy database:

```json
{"ok": false, "error": {"code": "database_busy", "message": "write lock not acquired within 5000 ms", "retryable": true, "details": {"operation": "write", "timeout_ms": 5000}}}
```

## 4. Schema status

`mcp/schema.sql` provides the required `caveat` columns:

- `kind TEXT NOT NULL CHECK (kind IN ('blocker', 'risk', 'note'))`
- `text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 500)`

The engine (M3) must enforce that `kind` changes only while the caveat is `open` (section 1.1). The schema CHECK constraints do not enforce this transition rule.
