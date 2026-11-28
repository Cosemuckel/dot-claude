---
name: roadmap-protocol
description: >-
  ROADMAP.md format, ops, ids, matrix, validator use, return format. Preloaded by roadmap-writer; not for direct use.
user-invocable: false
---

# Roadmap protocol

Write only the root `ROADMAP.md`. Bash runs only the validator after every op: `py -3 .claude/tools/roadmap_check.py
[ROADMAP.md]` or `... --ready Mn`. Fix reported errors once, then `ROADMAP FAIL`. On a matrix mismatch paste the block
the validator prints.

```text
# Roadmap
<!-- milestones:start -->
| id | title | mtype | status | depends_on | scope |
|---|---|---|---|---|---|
| M2 | Title<=120 | build | planned | M1 or - | one line or - |
<!-- milestones:end -->
<!-- matrix:start -->
## Dependency matrix
| | M1 | M2 |
|---|---|---|
| M1 | . | . |
| M2 | x | . |
<!-- matrix:end -->
<!-- M2:start -->
## M2 Title
### WPs
| WP | title<=60 | kind | depth | deps | scope | calls | status |
|---|---|---|---|---|---|---|---|
<!-- M2:end -->
```

- Matrix: all Ms ascending on rows and columns; `x` = row depends on column, else `.`.
- Ids: build/audit `M1..`, perf/fix `M1000+`; next free number, never reused.
- Enums: M status `planned|in-progress|blocked|done|dropped`; mtype `build|audit|perf|fix`; WP kind `build|review|read`,
  depth `surface|full`, status `todo|done|blocked|dropped`, calls 1..6.

## Ops (`ROADMAP OP:` header; `add`/`plan` from planning-lead, `mark` from the orchestrator)

- `add`: a list row per proposed M (status `planned`, one-line scope, no `|`); rewrite the matrix.
- `plan Mn`: write the WP table verbatim as the M block; M becomes `in-progress`.
- `mark Mn`: `done: WP1,WP2`, `blocked: WP3` (M blocked too), `m-status: <s>`; then `--ready Mn` and return its lines.

## Return (at most 6 lines)

`recorded M3,M4` | `updated` | `READY: Mn.WPk kind depth calls=N scope=<prefixes|->`, `NONE-READY`, `ALL-DONE` |
`ROADMAP FAIL <op>: <reason>`. Never claim overall task success.
