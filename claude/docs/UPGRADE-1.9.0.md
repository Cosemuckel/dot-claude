# Upgrade notes — 1.9.0 (slim kit)

## What shrank
- Always-loaded context (`CLAUDE.md` + unscoped rules): 11,878 chars -> about 7,950 bytes (cap 8,000 bytes). Always-loaded
  files are now `CLAUDE.md`, `00-core`, `18-task-sizing-and-delegation`, `30-stage-boundaries`.
- `agents/orchestrator.md`: 5.6 KB -> 3.7 KB; session handoff moved into the `session-handoff` skill.

## Removed
- Rules: `100-reliability-security`, `150-git`, `26-investigation-and-audit`, `45-playbooks`, `28-project-vault`. Content
  survives in `00-core` (safety, git, playbook routing), `30-stage-boundaries` (audit/diagnose report-only,
  verification), `orchestrator.md` and the `vault-protocol` skill (vault). `110`/`120` are path-scoped.
- Hooks: the Bash cost-watchdog prompt hook and the Agent proportionality prompt hook. `agent_guard.py` now rejects
  `research-lead`/`planning-lead` for TRIVIAL/SMALL and keeps graph, class, and budget enforcement. The `SubagentStop`
  completion-review prompt hook stays; the Stop hook is the deterministic `stop_guard.py`.
- MCP: Playwright is off by default; Context7 is only in `research-lead`.

## Added
- `skills/session-handoff`: at stage boundaries or about 8 agent returns, write a state summary of at most 40 lines to
  `.claude/.session/handoff.md` and start fresh with `/clear`.

## Enabling Playwright for UI tasks
See `docs/MCP.md`.

## Upgrading
Use `kit_upgrade` (`--check`, then `--apply`). Unmodified retired rules are deleted; modified ones are kept and
reported as conflicts.
