# Handoff notes

Context and TODOs recorded for later sessions. Not part of the kit runtime.

## A) Cost-reduction goals (from user's usage analysis)

1. Reduce parent conversation growth. Largest sessions consume hundreds of millions of cache-read tokens.
   Status: addressed by the `session-handoff` skill (compact state summary + fresh session); evaluate in
   real use (see "Open TODO (2026-11-28)").
2. Make subagents context-isolated. Subagents total about 3.83B cache reads.
   TODO: give subagents a concise task description, relevant paths, acceptance criteria and only the
   necessary project instructions. Never pass investigation histories.
3. Stop re-processing large tool/instruction prefixes.
   TODO: find duplicated instructions, large tool schemas, MCP server definitions and project docs that
   are shared across every agent.

## B) Pending from an earlier session (other repos; do NOT touch from here)

Repos: `pumpfun-bot` and `study_platform_2-0` (not this repo).
Gemini/Groq `cloud_infer.py` fix plan (user approved in principle, not started):
- Default Gemini model to `gemini-3.5-flash-lite` (3.1-flash-lite returns 503 overload; 2.5-flash-lite
  returns 404, retired for new users). Default Groq model to `openai/gpt-oss-20b`.
- Add distinct error codes `model_not_found` (404) and `overloaded` (503), with key-scrubbed snippets.
- 404 and auth errors must not trip the circuit breaker; `smoke` ignores the breaker.
- Add a `cloud_infer.py models` command.
- Update mock tests and docs.
- Re-run `smoke` once from pumpfun-bot.
- Re-apply the kit upgrade to both projects (status: `study_platform_2-0` is on 1.12.0; `pumpfun-bot` still
  pending, see below).
Note: the kit source for `cloud_infer.py` is `claude/hooks/cloud_infer.py`. As of kit 1.12.0 it only serves
the five repo jobs, and `smoke`/`--bench` run all five (the earlier "uncommitted edits, kit 1.8.0" note is stale).

## Open TODO (2026-11-28)

- [ ] Gemini/Groq `cloud_infer` fix for `pumpfun-bot` and `study_platform_2-0` (plan in section B). Re-check
  the plan items against the current `claude/hooks/cloud_infer.py` (five repo jobs; `smoke`/`--bench` run all
  five): default models `gemini-3.5-flash-lite` / `openai/gpt-oss-20b`, `model_not_found` + `overloaded`
  codes, 404/auth must not trip the breaker, `models` command, mocks/docs, one `smoke` run from pumpfun-bot.
- [ ] Install kit 1.12.0 into `pumpfun-bot` (only `study_platform_2-0` is upgraded): run
  `claude/tools/kit_upgrade.py --check`, then `--apply`.
- [x] Install kit into THIS repo's live `.claude/` (done: 1.13.0; 2026-11-29 `--check` was a no-op, no drift). Rules: `KIT-INSTALL.md`.
- [ ] In `study_platform_2-0` new session: tell it the system changed (no vault); move the roadmap into the
  project root as `ROADMAP.md` in the new format (see `claude/docs/UPGRADE-1.12.0.md`), put other plans in
  `docs/`, then delete `project-vault/` and the `obsidian` branch; restart the session to load new
  hooks/agents.
- [ ] Fix `evals/kit_upgrade_check.py` when run inside an installed project that has `.cloud/`:
  `FileExistsError` at `(dirty / ".cloud").mkdir()` (~lines 314/316/457/317); use `exist_ok=True`.
- [ ] Always-loaded text has only 6 B headroom (7,994 / 8,000): trim before adding anything.
- [ ] Live-test (not covered by evals): nested spawn orchestrator -> planning-lead -> roadmap-writer at depth 2
  (`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=2`) and nested-call identification in `agent_guard`; planning-lead no
  longer has `permissionMode: plan` (verify the nested writer can edit); parallel independent Milestones; the
  strictly linear WP flow (implementers never test; main dispatches testing-lead).
- [ ] Eval gaps: mutation-test the new `roadmap_guard`/`agent_guard` checks; test symlink escapes and paths
  with spaces in `roadmap_guard`.
- [ ] Not encoded: a separate "WP failed its test -> back to implementer" branch beyond the existing
  one-rework-then-blocked rule.
- [ ] Known loosening to revisit: roadmap-writer calls are budget-exempt (only the cap of 16 per prompt bounds
  them); Bash cost-watchdog hook removed with no replacement; one Haiku SubagentStop prompt hook remains
  (cutting it = more savings).
- [ ] Parent-session growth (A.1): evaluate the `session-handoff` skill in real use; consider disabling the
  global `computer-use` MCP in `~/.claude` if unused.
- [ ] Housekeeping: LF/CRLF warnings in the working copy (consider `.gitattributes`).
