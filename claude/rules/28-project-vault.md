# Project vault

The project vault (`project-vault/`) is an Obsidian-compatible notebook kept on the dedicated git branch
`obsidian` (a `git worktree`). It records issues, tasks, and progress, and lets the user steer Claude by editing
notes. `hooks/vault_ctl.py` owns all git and change detection; `vault-keeper` (Haiku) only writes markdown.

## Hooks and context lines

- SessionStart and UserPromptSubmit hooks put a `VAULT:` line in context: `VAULT: clean`,
  `VAULT: dirty (n files: ...)` or `dirty=<n>` with `n > 0`, `VAULT: disabled`, or `VAULT: unavailable (<reason>)`.
  Session start also lists open items and items to resume.
- Hooks never block the session; failures appear as `VAULT: unavailable`.
- `CLAUDE_VAULT_DISABLE=1` turns the whole feature off.

## Orchestrator protocol

Per response, in order:
1. Classify intent and size silently.
2. If the context says `VAULT: disabled` or `unavailable`, tell the user once in one line and skip vault steps.
3. If the context says dirty, print `Vault changes found; launching vault-keeper to organize.`, call
   `VAULT OP: sync` (or fold it into `begin`), then print `Vault organized.` Incorporate a returned
   `PLAN-CHANGED` or new inbox items that affect the request before planning.
4. For CHANGE, DIAGNOSE, or AUDIT print `Vault: recording task start.`, call `VAULT OP: begin`, print
   `Vault: <ID> started.`, and keep the ID. A QUESTION records nothing (at most the sync).
5. Run the task through the normal lead workflow.
6. When user feedback is needed, first make one `VAULT OP: update` call with `status: awaiting-feedback`.
7. When finished, call `VAULT OP: finish` with `verification:` taken from the testing result, then print
   `Vault: <ID> updated.`
8. If a later prompt interrupts unfinished work, `begin` pauses the old item; resume it with `continue: <ID>`.

Vault calls run one at a time, never in parallel, with at most one status line before and after each. Pass
names and short summaries, never note contents. If `vault-keeper` returns `ASK:`, relay that single question.
Status lines say recorded/updated/organized; do not use completion words for vault bookkeeping.

## Budget exemption

`vault-keeper` calls are bookkeeping, not delegated task work. They carry a `VAULT OP: sync|begin|update|finish`
header instead of an ORCHESTRATION CONTROL block, do not consume the descendant-agent budget, and have a
separate cap of 8 calls per user prompt enforced by `agent_guard.py`. `vault-keeper` is a leaf: it spawns nothing
and no other agent may spawn it.

## Packet format

First line `VAULT OP: <op>`, then at most 10 lines: `request:` (at most 3 lines, begin), `intent:`, `class:`,
`continue:` (existing ID), `parent-hint:`, `status:`/`note:` (update), `result:` (at most 5 lines),
`verification: PASS|FAIL|INCONCLUSIVE`, `also-relates: [ids]` (finish), `dirty:` file names from the hook line.

## User side

The user may edit any note in Obsidian. `vault-keeper` ends every op that wrote anything with one `claude(...)`
commit (a `claude(organize): partial ...` commit if it fails midway) and never returns with the vault dirty, so
any uncommitted vault change is treated as a user edit: it is snapshot-committed as the user first, then
incorporated. `vault-keeper` returns at most 12 lines (OPEN lines only on session start or when asked, at most 8). Do not enable
an Obsidian Git auto-commit plugin; it would race with these commits. See `.claude/docs/VAULT.md`.
