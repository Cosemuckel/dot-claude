# Upgrade notes — 1.5.0

## Project vault

- Added an Obsidian-compatible project vault (`project-vault/`) kept on a dedicated `obsidian` git worktree branch. See
  `VAULT.md` for the user guide and `rules/28-project-vault.md` for the protocol.
- New deterministic controller `hooks/vault_ctl.py` (stdlib only, launched with `py -3`): `ensure`, `status`, `diff`,
  `commit`, `log`, `open`, `next-id`, `tracker`, `session-start`, `prompt-check`. All git, bootstrap, and
  change detection live here. Set `CLAUDE_VAULT_DISABLE=1` to disable the feature.
- New `SessionStart` (matcher `startup|resume|clear`) and `UserPromptSubmit` hooks run `vault_ctl.py` and always exit 0;
  failures are reported as `VAULT: unavailable (...)` in context.
- New agent `vault-keeper` (`claude-haiku-5-5`, low effort, leaf) with preloaded skill `vault-protocol`. It only writes
  markdown under `project-vault/`.
- New `PreToolUse` hook `hooks/vault_guard.py` (matcher `Write|Edit|Bash`). It acts only for `vault-keeper`: writes must
  stay inside `project-vault/`, Bash must be a plain `py -3 .../hooks/vault_ctl.py ...` call. Violations exit 2; internal
  errors are non-blocking for every other agent. It does not set `onFailure: block`.

## Agent guard and budgets

- `agent_guard.py`: `vault-keeper` is allowed only from `orchestrator`. Its calls need a `VAULT OP: sync|begin|update|finish`
  header instead of an ORCHESTRATION CONTROL block, do not consume the descendant-agent budget or set the task class, and
  are capped at 8 per `prompt_id` (`vault_consumed` in the ledger). The guard remains fail-closed.
- The orchestrator's `tools:` string now ends with `vault-keeper`; the main chat still has only the `Agent` tool.
- The Agent watchdog prompt treats `vault-keeper` calls as bookkeeping.

## Rules and docs

- New rule `28-project-vault.md`; updated rules 00, 18, 30, 150 and `CLAUDE.md` with vault exceptions.
- `permissions.allow` gains `Bash(py -3 *vault_ctl.py *)`.

## Checks

- `structural_check.py` pins the new files, hooks, agent, skill, and version. `runtime_contracts.py` adds vault agent-guard,
  tool-guard, note, and controller checks that run in temporary directories only. If git is missing the controller check
  reports INCONCLUSIVE (exit code 2), not PASS.

## Migration

No action is required. The first session after upgrade creates `project-vault/` and adds it to the repository-local
exclude file. Obsidian is optional.
