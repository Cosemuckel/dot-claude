# Handoff notes

Context and TODOs recorded for later sessions. Not part of the kit runtime.

## A) Cost-reduction goals (from user's usage analysis)

1. Reduce parent conversation growth. Largest sessions consume hundreds of millions of cache-read tokens.
   TODO: workflow where the main agent periodically writes a compact working-state summary and starts a
   fresh session instead of accumulating history.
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
- Re-apply the kit upgrade to both projects.
Note: the kit source for `cloud_infer.py` is `claude/hooks/cloud_infer.py` (uncommitted edits present, kit 1.8.0).
