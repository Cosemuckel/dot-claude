# Upgrade notes — 1.8.0

## Done
- `tools/agentctl.py`: five local-first context-reduction jobs (`microreader`, `logs`, `diff`, `mcp`, `packet`) for
  implementation/testing agents; allowed by one `settings.json` entry. See `docs/CLOUD.md`.
- Data policy: repo content goes to Gemini/Groq only for jobs listed in `cloud.json` `repo_jobs` (default none), with
  strict redaction, a path deny-list, input caps, and a per-job daily quota.
- Hardening: repo-config git commands blocked (hardened git), 5 s regex timeout, tuned strict redaction (high-confidence
  refusal count, benign-code assignments kept), and `Edit`/`Write(.claude/cloud.json)` deny rules.
- Job ledger in `.claude/.cloud/usage.jsonl`, shown by `cloud_infer.py status`; `evals/agentctl_check.py` (offline).

## Dropped by user decision
Gemini CLI / CLI-MCP worker dropped by user decision (possibly deprecated/badly supported).

## Deferred by user decision
30-50 case benchmark, extra telemetry beyond the ledger, shadow mode, Bash dump-guard classification via cloud, extra
vault suggestions (task extraction, relations, event summaries), agentctl beyond these five jobs, rollout to other
projects, agentctl for read-only roles.

## Upgrading
Upgrade via `kit_upgrade` (`--check`, then `--apply`). `cloud.json` and `.cloud/` are user-owned and never touched.
No always-loaded context change (11,878 / 12,000 chars).
