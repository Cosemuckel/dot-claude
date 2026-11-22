# Project vault

The project vault is an Obsidian-compatible folder, `project-vault/`, at the project root. It records the issues and
tasks Claude works on, shows progress as a tree, and lets you steer Claude by editing notes. Protocol for Claude:
`.claude/rules/28-project-vault.md`. Mechanics: `.claude/hooks/vault_ctl.py` (stdlib Python, launched with `py -3`).

## How it is stored

- The vault is a `git worktree` of a dedicated branch named `obsidian`. Your branch, index, and HEAD are never touched.
  `/project-vault/` is added to the repository-local `.git/info/exclude`; no tracked file is edited.
- Not a git repository (or no commits yet): the vault becomes its own small nested repository on branch `obsidian`
  (excluded from a host repository via `.git/info/exclude` when there is one).
- git not installed: a plain folder with seed files. Changes (including deletions) are detected by content hash against a
  `.vault-manifest.json` written at each sync; a missing or corrupt manifest reads as dirty. There is no history.
- `CLAUDE_VAULT_DISABLE=1` in the environment turns the feature off completely (hooks report `VAULT: disabled`).

## Using it

1. Open the folder `project-vault` in Obsidian (File > Open vault).
2. Add free-text bullets under `## user-new` in `Inbox.md`. At the next prompt Claude files each as an issue or task
   and moves it under `## processed` as `- -> [[I-0004-slug]]`. A bullet that starts with `? ` is waiting for your
   clarification.
3. You may edit any note. `## User` sections are yours alone: Claude reads them and never rewrites them. If you edit an
   existing note's `## Plan`, Claude logs `user changed plan`, sets the status to `planned`, and takes the new plan
   into account before continuing.
4. `Overview.md` has your own prose plus a generated `## Progress` tree between the `tracker` markers. Ticking a
   checkbox or editing a status there is read back as a status change before the tree is regenerated.

Note layout: `issues/I-0001-slug.md` and `tasks/T-0001-slug.md` with single-line frontmatter (`type`, `id`, `title`,
`status`, `parents`, `related`, `created`, `started`, `finished`, `branch`, `source`) and the sections `## Problem`,
`## Plan`, `## Children`, `## User`, `## Log`. Statuses: `new`, `planned`, `queued`, `in-progress`, `paused`,
`awaiting-feedback`, `blocked`, `done`, `dropped`. `done` is only set after verification reports PASS. Several items
may be `in-progress` at once; nothing is paused automatically.

## Queue, events, schema 2

- Optional note fields: `depends_on: ["T-0001"]` (hard prerequisites), `priority` (`low|normal|high|urgent`),
  `milestone`, `write_scope: ["src/a"]` (path prefixes). `parents` is hierarchy; `related` never blocks.
- `py -3 .claude/hooks/vault_ctl.py queue` derives, for `queued` notes, `ready`, `waiting-dependency` (prerequisite not
  `done`, missing, or in a cycle), or `waiting-conflict` (write scope overlaps an in-progress or earlier-ready note;
  an empty scope runs serially). Nothing is stored. `queue --write-view` regenerates the Mermaid dependency graph and
  queue list between the markers in `views/queue.md`; text outside the markers is yours.
- `events/events.jsonl` is an append-only log (`id, ts, entity, type, actor, from, to, summary`), written by `new` and
  `log-event`.
- `.vault-schema` holds `2`. A 1.5.0 vault is upgraded once, at the next session start, by adding that marker and the
  `events/` and `views/` folders (commit `claude(migrate): vault schema 2`); the upgrade waits while you have
  uncommitted vault edits. Existing notes stay valid, since every new field is optional.
- Not built yet: batches as notes, leases and heartbeats, a milestone timeline view, JSON graph export, JSON schemas.

## Do not enable an Obsidian Git auto-commit plugin

Claude ends every operation that wrote anything with one commit and never leaves the vault dirty, so any
uncommitted change in the vault is treated as your edit and is snapshot-committed (author `vault-user`) before
anything else happens. An auto-commit plugin would race with this and
blur who changed what.

## Git recovery

All history is on branch `obsidian`.

```text
git log obsidian --oneline                  # full history (or: git -C project-vault log)
git show obsidian~3:tasks/T-0007-x.md       # an older version of a note
git -C project-vault revert <commit>        # undo one commit without rewriting history
```

If you delete the `project-vault` folder, the next session re-creates it from the `obsidian` branch (state
`reattached`) with full history. Claude never resets, cleans, or rewrites the vault.

## Hook context lines

SessionStart and UserPromptSubmit add a `VAULT:` line to Claude's context: `clean`, `dirty (n files: ...)`,
`disabled`, or `unavailable (<reason>)`. Hooks never block a session; failures show up as `unavailable`.

Manual use (from the project root): `py -3 .claude/hooks/vault_ctl.py status|diff|log|open|ensure|queue`.
