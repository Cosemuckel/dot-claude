# Upgrade notes — 1.7.0

## New
- `hooks/cloud_infer.py`: advisory Gemini/Groq triage of one vault note with redaction, quotas, breaker, cache, and Haiku
  fallback; see `docs/CLOUD.md`. Off unless `claude_code_gemini` / `claude_code_groq` is set.
- `vault_ctl.py suggest` and a `vault_guard.py` allowlist entry for it (see `skills/vault-protocol/SKILL.md`).
- `evals/cloud_mock_check.py`: offline mock-server suite (no network, fake keys).

## Deliberately not built
Vault MCP, Gemini CLI worker, `agentctl`, telemetry beyond the local usage ledger, a context-audit tool, and a 30-50 task
benchmark (replaced by `cloud_infer.py smoke --bench`).

## Upgrading
`py -3 <kit>/tools/kit_upgrade.py --check`, then `--apply`. No always-loaded context change (11,878 / 12,000 chars).
`.claude/cloud.json` and `.claude/.cloud/` are user-owned and never touched by the upgrader. Rolling 1.7.0 out to
projects is pending; live provider verification is pending until the user runs `smoke` with keys set.
