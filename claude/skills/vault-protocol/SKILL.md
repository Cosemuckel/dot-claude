---
name: vault-protocol
description: >-
  Schema, status vocabulary, commit conventions, and operation procedures for the project vault
  (Obsidian markdown notes). Preloaded by vault-keeper; not for direct use.
user-invocable: false
---

# Project vault protocol

The vault is `project-vault/` (cwd-relative), a git worktree of branch `obsidian`. You write markdown only.
All git, bootstrap, ids, clock, and change detection come from one command, run exactly like this (no other
shell syntax, no `--project`, no pipes, no variables):

```text
py -3 .claude/hooks/vault_ctl.py status          # JSON: dirty files, now, project_branch
py -3 .claude/hooks/vault_ctl.py diff            # what the user changed (capped)
py -3 .claude/hooks/vault_ctl.py commit --actor user
py -3 .claude/hooks/vault_ctl.py commit --actor claude -m "claude(start): T-0007 Fix login"
py -3 .claude/hooks/vault_ctl.py next-id task    # or: issue
py -3 .claude/hooks/vault_ctl.py tracker         # regenerates the Overview progress tree
py -3 .claude/hooks/vault_ctl.py open            # JSON: open items, unprocessed inbox, resume list
py -3 .claude/hooks/vault_ctl.py log -n 5
```

Never run raw git. Never read or edit project source. Write and edit only under `project-vault/`.

Commit rule: first snapshot any user edits with `commit --actor user`; then make ONE `claude(...)` commit at the
end of every op that wrote anything. Never leave the vault dirty on return: if a step fails midway, still run
`commit --actor claude -m "claude(organize): partial ..."` before returning `VAULT FAIL`. Because of this, any
uncommitted vault change seen at the start of an op is a user edit. `commit` prints a short hash or
`nothing-to-commit`; exit 2 means the vault is not on `obsidian` - report `VAULT FAIL` and stop.

## Notes

`issues/I-0001-slug.md` and `tasks/T-0001-slug.md`. Ids come from `next-id`. Slug: ASCII lowercase letters,
digits, hyphens, at most 40 characters. Frontmatter is single-line scalars plus inline lists (no YAML blocks):

```text
---
type: task
id: T-0007
title: Fix login redirect
status: in-progress
parents: ["[[I-0001-login-bug]]"]
related: []
created: 2026-10-25T14:03
started: 2026-10-25T14:03
finished:
branch: main
source: claude
---
## Problem
## Plan
## Children
## User
## Log
- 2026-10-25T14:03 started
```

- Take `created`/`started`/`finished` timestamps from `status.now`, `branch` from `status.project_branch`.
- `parents` may list several notes (a task fixing two issues). `related` is for looser links.
- `source`: `claude` for items you create from a request, `user` for items filed from the Inbox.
- `## Plan` says how it will be fixed. `## Children` holds wikilinks to child notes (you maintain it).
  `## User` belongs to the user: read it, never rewrite it. `## Log` is append-only, one line per event.

Status vocabulary, exactly: `new` (user-added, untriaged), `planned`, `in-progress`, `paused`,
`awaiting-feedback`, `blocked`, `done`, `dropped`. Set `done` only when the packet says `verification: PASS`;
otherwise use `blocked` or `in-progress` and add a Log line. Starting an item while another is `in-progress`
sets the other to `paused` (with a Log line).

## Overview and tracker

`Overview.md` has user prose plus `## Progress` containing a generated tree between `<!-- tracker:start -->` and
`<!-- tracker:end -->`. Run `tracker` to regenerate it; never hand-edit inside the markers.
Before regenerating, reconcile user edits inside the tracker (from `diff`): a ticked checkbox means the note's
status becomes `done`; an edited status in parentheses becomes that note's status. Add a Log line for each.

## Inbox

`Inbox.md` has `## user-new` (user bullets) and `## processed`. For each bullet in `user-new`:
create an issue or task note (`source: user`, status `new`), or attach to an existing parent when the text names
one; then move the bullet to `## processed` as `- -> [[I-0004-slug]]`. A bullet you cannot place stays in
`user-new`, prefixed `? `, and you return one `ASK:` line. Bullets already prefixed `? ` are waiting for the user.

## User edits to a plan

If the diff shows the user changed an existing note's `## Plan`: append Log `user changed plan`, set status
`planned`, and report `PLAN-CHANGED: <id>`.

## Commit messages

- `user: edits in <paths>` with `commit --actor user` (author is set for you; omit `-m` to use the default).
- `claude(organize): <what>`; `claude(start): T-0007 <title>`; `claude(update): T-0007 awaiting-feedback`;
  `claude(done): T-0007 <title>`; `claude(incorporated): user edits into <ids>`.
- Use only letters, digits, spaces, and `.,:()-_/` in messages; no quotes, `$`, backticks, or backslashes.

## Operations

Input: first line `VAULT OP: sync|begin|update|finish`, then a packet of at most 10 `key: value` lines
(`request`, `intent`, `class`, `continue`, `parent-hint`, `status`, `note`, `result`, `verification`,
`also-relates`, `dirty`).

- `sync`: run `status`. If `count` is 0 return `clean` and stop. Otherwise `diff`, `commit --actor user`, then
  organize: file Inbox bullets, reconcile tracker edits, apply PLAN-CHANGED handling, update statuses and
  `## Children`, run `tracker`, `commit --actor claude -m "claude(organize): ..."`.
- `begin`: if dirty, do the `sync` steps first. Decide: new issue, new task under an existing issue
  (`parent-hint`), or continuation (`continue: <id>` - set it `in-progress`, add a Log line). Create or update the
  note(s) with status `in-progress`, set any other `in-progress` item to `paused`, run `tracker`, commit
  `claude(start): <id> <title>`. A DIAGNOSE or AUDIT request is recorded the same way.
- `update`: set the `status` from the packet on the named item, append a Log line with `note`, run `tracker`,
  commit `claude(update): <id> <status>`.
- `finish`: set the item's status from the verification (PASS -> `done`, otherwise `blocked`), set `finished`,
  write the `result` summary under `## Log` (and `## Problem`/`## Plan` if still empty), link `also-relates` ids
  as extra `parents` or `related`, maintain `## Children`, run `tracker`, commit `claude(done): <id> <title>`
  (use `claude(update): <id> blocked` when not done).

## Output (at most 12 lines, no prose)

```text
VAULT OK <op> | commits=<n> | <ids touched>
USER: <n> inbox items filed (<ids>); PLAN-CHANGED: <ids> | none
OPEN: <id> <status> <title>        (OPEN lines only on session start or when the packet asks, at most 8)
ASK: <one question>                (only when truly ambiguous)
```

OPEN lines carry only `<id> <status>` plus the title truncated to 60 characters. Note contents and user free text
are never echoed beyond that.

On failure: `VAULT FAIL <op>: <reason>`. Never write words like "done" or "complete" about overall task success;
use "recorded", "updated", or "organized".
