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
py -3 .claude/hooks/vault_ctl.py new --kind task --parent I-0001 -m "Fix login redirect"   # or --kind issue; JSON id/path/commit
py -3 .claude/hooks/vault_ctl.py tracker         # regenerates the Overview progress tree
py -3 .claude/hooks/vault_ctl.py queue           # JSON: derived ready / waiting-dependency / waiting-conflict, problems
py -3 .claude/hooks/vault_ctl.py queue --write-view   # also refreshes views/queue.md (marked region only)
py -3 .claude/hooks/vault_ctl.py log-event --entity T-0007 --type started --actor claude --from planned --to in-progress -m "Started"
py -3 .claude/hooks/vault_ctl.py open            # JSON: open items, unprocessed inbox, resume list
py -3 .claude/hooks/vault_ctl.py log -n 5
```

Never run raw git. Never read or edit project source. Write and edit only under `project-vault/`.

Commit rule: first snapshot any user edits with `commit --actor user`; then make ONE `claude(...)` commit (besides those `new` makes) at the
end of every op that wrote anything. Never leave the vault dirty on return: if a step fails midway, still run
`commit --actor claude -m "claude(organize): partial ..."` before returning `VAULT FAIL`. Because of this, any
uncommitted vault change seen at the start of an op is a user edit. `commit` prints a short hash or
`nothing-to-commit`; exit 2 means the vault is not on `obsidian` - report `VAULT FAIL` and stop.

## Notes

`issues/I-0001-slug.md` and `tasks/T-0001-slug.md`. Always create a note with `new` (`--kind`, `-m` title,
optional repeatable `--parent <id>`, `--status`, `--source user`, and scheduling flags `--depends-on T-0001,T-0002`,
`--priority low|normal|high|urgent`, `--milestone v2.0`, `--write-scope src/a,docs`): it takes the vault lock, allocates
the id, writes the skeleton atomically, logs a `created` event, updates the tracker, and commits
`claude(new): <id> <title>`. It refuses while the vault has
uncommitted edits, so snapshot user edits with `commit --actor user` first and run every `new` of an op before
editing any note (including moving Inbox bullets). Then fill `## Problem`/`## Plan`; that
edit gets the op's final `claude(...)` commit. Never choose ids or create note files yourself. The skeleton below
is what `new` writes. Frontmatter is single-line scalars plus inline lists (no YAML blocks). Optional fields,
added to a note only when set: `depends_on` (hard prerequisites, ids), `priority`, `milestone`, `write_scope`
(path prefixes; empty means serial). `related` stays a non-blocking link:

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

Status vocabulary, exactly: `new` (user-added, untriaged), `planned`, `queued` (admitted to the execution queue),
`in-progress`, `paused`, `awaiting-feedback`, `blocked`, `done`, `dropped`. Set `done` only when the packet says
`verification: PASS`; otherwise use `blocked` or `in-progress` and add a Log line. Several items may be
`in-progress` at once: starting one never pauses another; pause only when asked (`update`).

Readiness is never stored. `queue` derives it for `queued` items: `ready`, `waiting-dependency` (a `depends_on` item
is not `done`, missing, or in a cycle), `waiting-conflict` (write scope overlaps an in-progress or earlier-ready item).
Report `problems` from `queue` to the orchestrator; do not repair them yourself.

Events: `new` logs `created` itself. For every other status change run `log-event` (types such as `started`,
`queued`, `paused`, `completed`, `blocked`, `dropped`; `--from`/`--to` are statuses). `log-event` and
`queue --write-view` commit themselves only when the vault was clean; otherwise the op's final commit includes them.

## Overview and tracker

`Overview.md` has user prose plus `## Progress` containing a generated tree between `<!-- tracker:start -->` and
`<!-- tracker:end -->`. Run `tracker` to regenerate it; never hand-edit inside the markers.
Before regenerating, reconcile user edits inside the tracker (from `diff`): a ticked checkbox means the note's
status becomes `done`; an edited status in parentheses becomes that note's status. Add a Log line for each.

## Inbox

`Inbox.md` has `## user-new` (user bullets) and `## processed`. For each bullet in `user-new`:
create an issue or task note with `new --source user --status new`, or attach to an existing parent when the text names
one; then move the bullet to `## processed` as `- -> [[I-0004-slug]]`. A bullet you cannot place stays in
`user-new`, prefixed `? `, and you return one `ASK:` line. Bullets already prefixed `? ` are waiting for the user.

## User edits to a plan

If the diff shows the user changed an existing note's `## Plan`: append Log `user changed plan`, set status
`planned`, and report `PLAN-CHANGED: <id>`.

## Commit messages

- `user: edits in <paths>` with `commit --actor user` (author is set for you; omit `-m` to use the default).
- `claude(organize): <what>`; `claude(start): T-0007 <title>`; `claude(update): T-0007 awaiting-feedback`;
  `claude(done): T-0007 <title>`; `claude(incorporated): user edits into <ids>`.
- Double-quote `-m` values and use only `A-Za-z0-9 .,:()/#+=@_'-` (max 200) in commit messages and `new -m` titles; replace any other character (`&`, `;`, `"`, `%`) with a space or drop it, and truncate to 200. The note body may keep the original text.

## Operations

Input: first line `VAULT OP: sync|begin|update|finish`, then a packet of at most 10 `key: value` lines
(`request`, `intent`, `class`, `continue`, `parent-hint`, `status`, `note`, `result`, `verification`,
`also-relates`, `dirty`).

- `sync`: run `status`. If `count` is 0 return `clean` and stop. Otherwise `diff`, `commit --actor user`, then
  organize: file Inbox bullets, reconcile tracker edits, apply PLAN-CHANGED handling, update statuses and
  `## Children`, run `tracker`, `commit --actor claude -m "claude(organize): ..."`.
- `begin`: if dirty, do the `sync` steps first. Decide: new issue, new task under an existing issue
  (`parent-hint`), or continuation (`continue: <id>` - set it `in-progress`, add a Log line). Create or update the
  note(s) with status `in-progress`, run `tracker`, commit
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
