# Upgrade notes - 1.12.0 (vault removed, root ROADMAP.md)

## What changed
- The project vault is removed entirely: no `project-vault/`, no `obsidian` branch worktree, no `VAULT OP`, no
  `SessionStart`/`UserPromptSubmit` hooks, no Inbox/Overview, no schema/events/git machinery, no auto-migration.
- Input is manual via the main chat only. Plans live in `ROADMAP.md` in the project root; all other plans and design
  documents go in the project's `docs/` folder.
- `roadmap-writer` (Haiku, low) writes only the root `ROADMAP.md`; `hooks/roadmap_guard.py` enforces that and limits Bash
  to `tools/roadmap_check.py`. `planning-lead` dispatches it for `add` and `plan Mn` and returns only counts plus one-sentence
  summaries to main; the orchestrator dispatches it for `mark Mn` (`ROADMAP OP: add | plan Mn | mark Mn`; cap 16 per
  prompt, budget-exempt). No other lead may.
- WP statuses are `todo|done|blocked|dropped` (no `running`); the milestone list has no `WPs` column. Format and flow:
  [`ROADMAP.md`](ROADMAP.md).

## Linear milestone flow
Per WP: the lead does the work and returns to main; if a test is needed, main (never the implementer) dispatches
`testing-lead` (surface for build WPs, full only for the final review/full WP); main then marks the WP done via
`ROADMAP OP: mark Mn`. `implementation-lead`/`implementation-worker` never dispatch testers or run suites/e2e/browser/
integration/full builds (quick compile/lint/typecheck only) and return "impl done" + files + what to test. Only WPs
without mutual deps run in parallel; independent Milestones may run in parallel (disjoint scopes, per-prompt budget).

## Retired files (deleted by `kit_upgrade` when unmodified)
- `hooks/vault_ctl.py`, `hooks/vault_guard.py`
- `agents/vault-keeper.md`
- `skills/vault-protocol/`
- `docs/VAULT.md`

## New files
- `agents/roadmap-writer.md`, `hooks/roadmap_guard.py`, `tools/roadmap_check.py`
- `skills/roadmap-protocol/SKILL.md`
- `docs/ROADMAP.md`, `docs/UPGRADE-1.12.0.md`

## Agent graph
`agent_guard.py` adds `roadmap-writer` to the `planning-lead` children; `planning-lead` drops `permissionMode: plan` (its
tools already exclude Write/Edit/Bash). Depth stays 2 (orchestrator -> planning-lead -> roadmap-writer).

## Settings
The kit's `settings.json` drops the `SessionStart` and `UserPromptSubmit` vault hooks, points the `Write|Edit|Bash`
`PreToolUse` guard at `roadmap_guard.py`, and allows `Bash(py -3 *roadmap_check.py *)` instead of the `vault_ctl.py` entry.
If you edited `settings.json`, the merge keeps your version: remove the vault hooks manually (the two `vault_ctl.py`
entries, the `vault_guard.py` entry, and the `vault_ctl.py` permission), then add the `roadmap_guard.py` hook and the
`roadmap_check.py` permission. Leftover vault hooks fail silently or error because the scripts are gone.

## Upgrading
`kit_upgrade --check`, then `--apply`. Restart Claude Code with a NEW session afterwards (a running session keeps the old
configuration).

## Migrating an existing vault (manual; the kit does not automate this)
Tell the new session:

> The system changed (no vault anymore); copy ROADMAP.md from project-vault/ into the project root and adapt it (drop
> Inbox/Overview/Graph/Log sections, the WPs column, `running` statuses, schema/frontmatter), put other plans in docs/,
> then delete the project-vault/ folder and the `obsidian` branch.

The validator (`py -3 .claude/tools/roadmap_check.py`) reports anything that still does not match the format.
