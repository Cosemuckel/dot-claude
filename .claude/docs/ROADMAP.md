# ROADMAP.md

Since 1.12.0 the kit's only persistent plan record is `ROADMAP.md` in the project root. There is no vault, no session
hook, no schema, and no git machinery. Input is manual: you tell the main chat what you want; nothing is synced from
files. All other plans and design documents live in the project's `docs/` folder.

## Format

```text
# Roadmap
<!-- milestones:start -->
| id | title | mtype | status | depends_on | scope |
|---|---|---|---|---|---|
| M2 | Title (<=120 chars) | build | planned | M1 or - | one line or - |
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
| WP | title | kind | depth | deps | scope | calls | status |
|---|---|---|---|---|---|---|---|
<!-- M2:end -->
```

- Milestone ids: build/audit `M1..`; perf/fix `M1000+`. `mtype`: `build|audit|perf|fix`. M status:
  `planned|in-progress|blocked|done|dropped`.
- The matrix lists Ms ascending on rows and columns; `x` = row depends on column, else `.`. The writer hand-writes it; the
  validator prints the expected block on a mismatch.
- WP table: `kind` `build|review|read`, `depth` `surface|full`, `deps` `WP1,WP2` or `-`, `scope` write-scope path prefixes
  or `-`, `calls` 1..6 (estimated descendant agents), `status` `todo|done|blocked|dropped`.
- WP rules: each WP is ideally (test + audit it) or (implement/write it, then a test dispatched by main). Build WPs get
  surface tests only (build rows are `depth surface`); full checks are separate WPs. Build/perf/fix Ms end in a unique
  `review/full` sink that depends on every other WP; audit Ms have at least one `review/full`.
- An M is `done` only when all its WPs are done/dropped and the final `review/full` is done.

## Components

- `roadmap-writer` (Haiku, low): the only agent that writes `ROADMAP.md`; `hooks/roadmap_guard.py` blocks any other
  write path and any Bash command other than the validator. `planning-lead` dispatches it for `add` and `plan Mn`; the
  orchestrator dispatches it for `mark Mn`; `agent_guard.py` rejects every other parent.
- `tools/roadmap_check.py [ROADMAP.md]`: read-only validator (ids and series, cycles, matrix match, WP rules, done
  conditions). `--ready Mn` prints `READY: Mn.WPk kind depth calls=N scope=<prefixes|->`, `NONE-READY`, or `ALL-DONE`.
  The writer runs it after every op.

## Flow

Writer calls carry the header `ROADMAP OP: add | plan Mn | mark Mn` (cap 16 per prompt; exempt from the descendant
budget). TRIVIAL/SMALL requests skip the flow. The main session never relays tables.

1. `planning-lead` dissects the request into 1..n Ms and records them itself (writer `add`); it returns to main only the
   M count, one sentence per M, and `recorded` (or `ROADMAP FAIL`; the planner retries once first).
2. At M start `planning-lead` dissects the WPs and records them (writer `plan Mn`, M becomes `in-progress`); it returns
   the WP count, one sentence per WP, and `recorded`.
3. Main's writer `mark Mn` returns the ready WPs; main dispatches those without mutual deps in parallel (build ->
   `implementation-lead`; review -> `audit-lead` or `testing-lead`; read -> `micro-reader` or research), only if the
   remaining budget covers each WP's `calls`. Per WP, strictly linear: the lead does the work and returns to main; if a
   test is needed MAIN dispatches `testing-lead` (surface for build WPs, full only for the final review/full WP);
   implementers never run tests or dispatch testers; main's writer then `mark Mn done: WPk`, and main keeps a brief
   test result (audit WPs: where the report sits). Repeat with the next ready set.
4. A WP that still fails after one rework becomes `blocked`.
5. After the final `review/full` PASS main's writer marks the M done; main reports what was done and, where useful,
   summarizes the audit reports. Milestones with no dependence on each other may run in parallel (disjoint write scopes;
   the per-prompt budget still applies).
6. Findings too large for an inline fix go to the planner and become new Ms via its writer `add` (`M1000+` for fix/perf).

Writer replies are at most 6 lines: `recorded M3,M4`, `updated`, `READY:` lines, or `ROADMAP FAIL <op>: <reason>`; the
planner condenses them before reporting to main.
See `skills/roadmap-protocol/SKILL.md`, `skills/milestone-planning/SKILL.md`, and `playbooks/milestone-run.md`.
