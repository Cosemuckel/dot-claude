# Cloud triage (advisory)

`hooks/cloud_infer.py` can ask Gemini or Groq to triage ONE vault note (`classify`, `summarize`, `title`). The result is
advisory: Haiku (`vault-keeper`) stays authoritative, and any failure returns `ok: false` so the existing Haiku path runs.
It is off unless a key is set. The module never edits notes and has no CLI path that sends arbitrary text or a file.

## Keys and data
- Keys come only from environment variables `claude_code_gemini` and `claude_code_groq` (upper-case aliases work).
  They go only in request headers (Gemini `x-goog-api-key`, Groq `Authorization`), never to argv, files, logs, or cache.
- Sent: the note text (clipped to `max_chars`), after redaction, plus a fixed instruction. Never sent: other notes, file
  paths, git data, keys, `.env` files. A note containing a PEM private key is refused (`refused_pem`).
- Redaction masks key shapes (AIza, gsk_, sk-, ghp_, xox, AKIA, JWT, Bearer), `token=`/`password:` style values, emails,
  and absolute paths, plus the live key values. It is pattern-based: a secret in an unusual format can still leak.

## Switches and config
- `CLAUDE_CLOUD_DISABLE=1` turns it off. Optional user-owned `.claude/cloud.json` (never shipped, never touched by the
  upgrader); invalid fields fall back to defaults and are reported by `status`.
- Schema: `enabled`, `order`, `max_chars`, `cache_ttl_s`, `cache_max_entries`, `deadline_s`, and per provider under
  `providers.gemini|groq`: `model`, `timeout_s`, `rpm`, `rpd`, `max_output_tokens`, `cooldown_s`.

| field | default | field | default |
|---|---|---|---|
| `order` | gemini, groq | `max_chars` | 6000 |
| `timeout_s` / `deadline_s` | 10 / 20 | `cache_ttl_s` / `cache_max_entries` | 604800 / 500 |
| `rpm` / `rpd` | 10 / 100 | `max_output_tokens` | 512 |
| `cooldown_s` | 300 | models | `gemini-3.1-flash-lite`, `llama-3.3-70b-versatile` |

State lives in `.claude/.cloud/` (self-ignoring: `cache.json`, `state.json`, `usage.jsonl`; metadata only).
Local rpm/rpd quotas stop requests before they are sent (`quota`); 3 consecutive failures open a per-provider breaker for
`cooldown_s` (`breaker_open`); results are cached by redacted text and model. One retry on timeout, 5xx, or 429 with a
`Retry-After` of 5 s or less. `deadline_s` is a hard wall-clock cap (connect, headers, body, all attempts); a server
that drips bytes cannot hold a call open past it.

## Free tier and billing
Use free-tier keys with no billing attached; a client cannot enforce this. Free tiers may allow provider-side reuse of
prompts, so keep sensitive notes out of scope. Residual risk: pattern-based redaction. Known gaps: a key split across
lines, `token value` without a `:`/`=` separator, bare base64/hex blobs, and database URLs are not masked.
Model output is also screened: a reply containing a live key or a key-shaped string is dropped as `bad_schema`.

## Live check (user-run)
`py -3 .claude/hooks/cloud_infer.py status` (policy and counters, key presence as booleans) and
`py -3 .claude/hooks/cloud_infer.py smoke [--bench]` (fixed synthetic notes; `--bench` is 12 per provider, paced by rpm),
and `py -3 .claude/hooks/cloud_infer.py clear-cache` (empties the local result cache).
Request shapes and model names were checked against provider docs on 2026-11-22 but not live: live behaviour stays
INCONCLUSIVE until you run `smoke` with the keys set. Offline checks: `py -3 -B .claude/evals/cloud_mock_check.py`.

## Codes
`ok`, `disabled` (off switch), `no_key`, `timeout`, `http_429`, `http_5xx`, `http_other` (4xx, redirect), `bad_schema`
(invalid model output, unknown task), `breaker_open`, `quota`, `refused_pem`, `net_error`. Persistent `http_other` or
`bad_schema` after a provider change usually means model-name or response-shape drift: run `smoke`, then set
`providers.<name>.model` in `cloud.json`.

Test-only (honoured only with `CLAUDE_CLOUD_TEST=1`): `CLAUDE_CLOUD_TEST_GEMINI_URL`, `CLAUDE_CLOUD_TEST_GROQ_URL`
(loopback origins only), `CLAUDE_CLOUD_TEST_DIR` (replaces the kit dir for `cloud.json` and `.cloud/`).
