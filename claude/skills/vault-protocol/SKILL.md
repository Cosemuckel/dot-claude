---
name: vault-protocol
description: >-
  Schema 4 layout, status vocabulary, commit conventions, and operation procedures for the project vault
  (Obsidian markdown, ROADMAP-only). Preloaded by vault-keeper; not for direct use.
user-invocable: false
---

# Project vault protocol

The vault is `project-vault/` (cwd-relative), a git worktree of branch `obsidian`. You write markdown only.
All git, bootstrap, ids, clock, and change detection come from one command, run exactly like this (no other
shell syntax, no `--project`, no pipes, no variables):

```text
py -3 .claude/hooks/vault_ctl.py status          # JSON: dirty files, now
py -3 .claude/hooks/vault_ctl.py diff            # user changes (capped)
py -3 .claude/hooks/vault_ctl.py commit --actor user
py -3 .claude/hooks/vault_ctl.py commit --actor claude -m "claude(plan): M3"
py -3 .claude/hooks/vault_ctl.py open            # JSON: dirty, inbox, active Ms, next_milestone
py -3 .claude/hooks/vault_ctl.py log -n 5
py -3 .claude/hooks/vault_ctl.py new-m -m "Title" [--mtype build|audit|perf|fix] [--series normal|fix] [--depends-on M1,M2]
#   id M<n>; --series fix gives M1000+ (perf/fix); default mtype build (fix series: fix); status planned; scope cell `-`
py -3 .claude/hooks/vault_ctl.py dissect M3              # appends the empty M3 block (WP header) to ROADMAP.md
py -3 .claude/hooks/vault_ctl.py wp-check M3 [--write]   # validate the WP table (JSON errors); --write stores the checked result
py -3 .claude/hooks/vault_ctl.py wp-ready M3             # JSON: WPs ready to run
py -3 .claude/hooks/vault_ctl.py wp-set M3.WP1,M3.WP2 --status done   # only way to change WP statuses
py -3 .claude/hooks/vault_ctl.py m-set M3 --status planned|in-progress|blocked   # done/dropped only via finish
py -3 .claude/hooks/vault_ctl.py roadmap [--write]       # regenerate the dependency matrix and graphs
py -3 .claude/hooks/vault_ctl.py finish M3 [--status done|dropped]   # done needs all WPs done/dropped
```

Never run raw git or touch project source. Write and edit only under `project-vault/`.

Commit rule: first snapshot any user edits with `commit --actor user`; then make ONE `claude(...)` commit (besides
those `new-m` makes) at the end of every op that wrote anything. Never leave the vault dirty on return: if a step
fails, still run `commit --actor claude -m "claude(sync): partial ..."` before returning `VAULT FAIL`; so any
uncommitted change seen at the start of an op is a user edit. `commit` prints a short hash or `nothing-to-commit`;
exit 2 (vault not on `obsidian`): report `VAULT FAIL`, stop.

## ROADMAP.md (single source)

ROADMAP.md is the only plan file; there are no per-item notes. Layout, top to bottom:

1. User prose (yours to read, never rewrite).
2. The milestone list between `<!-- milestones:start -->` and `<!-- milestones:end -->`, one row per M:

   ```text
   | id | title | mtype | status | depends_on | scope | WPs |
   ```

   `new-m` appends the row with scope `-`; you set the scope cell (3-line summary squeezed into one cell, no `|`) with
   Edit on that row only. Never edit id, status, depends_on, or WPs cells: `m-set`, `wp-set`, `roadmap --write` own them.
3. The generated dependency matrix between `<!-- matrix:start -->` and `<!-- matrix:end -->` (rows and columns M
   ascending, `x` = row depends on column, capped at 60 nodes). Never hand-edit.
4. One block per dissected M, appended at the bottom between `<!-- Mn:start -->` and `<!-- Mn:end -->`: `## Mn Title`,
   `### WPs`, `### Graph` (graph markers with a generated Mermaid graph), `### Log`. A block exists exactly when the M
   is dissected. `dissect Mn` creates it; you fill WP rows (below) and append `### Log` lines.

WP rows, one per line, in the exact format (never reformat):

```text
| WP1 | title<=60 | kind build/review/read | depth surface/full | deps WP1,WP2 or - | scope prefixes or - | calls 1..6 | todo/running/done/blocked/dropped |
```

New rows start `todo`. Global WP form `M3.WP2`. Never hand-edit statuses or generated regions.

Statuses of an M: `planned`, `in-progress`, `blocked`, `done`, `dropped`. Set `done` only through `finish`, and only
when the packet says `verification: PASS`; otherwise `m-set ... blocked` plus a Log line.

## Inbox

`Inbox.md` has `## user-new` (user bullets) and `## processed`. Each bullet is a request for a new Milestone: run
`new-m` (status `planned`), set its scope cell, then move the bullet to `## processed` as `- -> M7`. A bullet you cannot
place stays in `user-new`, prefixed `? `, and you return one `ASK:` line. Bullets already prefixed `? ` are waiting for
the user. Run every `new-m` of an op before editing any file (`new-m` refuses a dirty vault).

## User edits

User edits to ROADMAP prose, the list, WP rows, or Inbox are snapshot-committed first (`commit --actor user`), then
honored: re-read the diff, and if the user changed a dissected M's WP rows run `wp-check Mn --write` and report
`PLAN-CHANGED: Mn`.

## Legacy schema 3 content

Folded once by the lazy schema 4 migration (only when the vault is clean): `milestones/` notes go into ROADMAP.md and
move to `archive/schema3/milestones/` (never deleted; commit `claude(migrate): vault schema 4`). Every other
pre-schema-4 folder and `Overview.md` stays as read-only history; no tool reads them and you never read or edit them.
Work only in `ROADMAP.md` and `Inbox.md`.

## Commit messages

- `user: edits in <paths>` with `commit --actor user` (author is set for you; omit `-m` to use the default).
- `claude(sync): <what>`, `claude(roadmap): M<ids>`, `claude(plan): Mn`, `claude(wave): Mn`,
  `claude(update): Mn blocked`, `claude(done): Mn`.
- Double-quote `-m` values and use only `A-Za-z0-9 .,:()/#+=@_'-` (max 200) in commit messages and `new-m -m` titles;
  replace any other character (`&`, `;`, `"`, `%`) with a space or drop it, and truncate to 200.

## Operations

Input: first line `VAULT OP: sync|roadmap|plan|update|wave Mn|finish Mn`, then a packet of at most 10 `key: value`
lines (`request`, `intent`, `class`, `status`, `note`, `result`, `verification`, `dirty`, `milestones`, `done`,
`blocked`; a WP table may follow the packet).

- `sync`: run `status`. If `count` is 0 return `clean` and stop. Otherwise `diff`, `commit --actor user`, then file
  Inbox bullets (`new-m`, set scope cells, move bullets to `## processed` as `- -> M7`), apply `PLAN-CHANGED` handling,
  commit `claude(sync): ...`.
- `roadmap`: for each proposed M in the packet run `new-m -m "..." --mtype T [--series fix] [--depends-on M1,M2]`
  (status `planned`; `--series fix` for perf/fix), then set each scope cell, run `roadmap --write`, commit
  `claude(roadmap): M<ids>`. Create every M of the op before editing any file.
- `plan`: `dissect Mn`, write the planner's WP rows (after the packet) verbatim under `### WPs` of the M block, run
  `wp-check Mn --write`, then (no errors) `m-set Mn --status in-progress`; commit `claude(plan): Mn`. Return
  `wp-check` errors as `VAULT FAIL plan: <errors>` after committing.
- `wave Mn`: apply `done:`/`blocked:` WP lists with `wp-set` (blocked WPs also `m-set Mn --status blocked`), run
  `wp-ready Mn`, `wp-set` the chosen ready WPs to `running`, commit `claude(wave): Mn`; return one `READY:` line per WP
  (`M3.WP2 build surface calls=3 scope=src/a`, max 8) or `NONE-READY`/`ALL-DONE`.
- `update`: `m-set Mn --status blocked|in-progress` from the packet and append one `### Log` line with `note` in the M
  block (or in the prose area when the M has no block); commit `claude(update): Mn <status>`.
- `finish Mn`: run `finish Mn`; it refreshes the matrix and graph. Commit `claude(done): Mn`. On an error from `finish`,
  return `VAULT FAIL finish: <error>`.

## Output (at most 12 lines, no prose)

```text
VAULT OK <op> | commits=<n> | <ids touched>
USER: <n> inbox items filed (<ids>); PLAN-CHANGED: <ids> | none
OPEN: M<n> <status> <title>        (when asked, max 8)
ASK: <one question>                (only when truly ambiguous)
READY: <M.WP> <kind> <depth> calls=<n> scope=<prefixes|->   (wave only)
```

OPEN lines carry only `Mn <status>` plus the title truncated to 60 characters. Note contents and user free text are
never echoed beyond that.

On failure: `VAULT FAIL <op>: <reason>`. Never write "done" or "complete" about overall task success; use "recorded",
"updated", or "organized".
