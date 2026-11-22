# Upgrade notes — 1.6.0

## Context diet

Always-loaded context (CLAUDE.md + unscoped rules): 38,515 chars / 31 files -> 11,878 chars / 9 files. General rules
are merged into `rules/00-core.md`; `110-documentation` and `120-dependencies` are path-scoped. `structural_check.py`
asserts the 12,000-char cap.

## Hardening

Vault controller and guard (`vault_ctl.py`, `vault_guard.py`) P0 fixes, shipped together with Vault v2.

## Upgrading: `tools/kit_upgrade.py`

From the project root: `py -3 <kit>/tools/kit_upgrade.py --check` prints a plan and changes nothing;
`--apply` backs up, applies, and rolls back on failure. Exit codes: 0 ok, 1 error (rolled back), 2 conflicts.
- Backups go outside the project (the printed directory); `.claude/.kit-state.json` records the baselines.
- Files you modified are kept; a patch is written to `.claude/upgrade-conflicts/`. `settings.json` is merged by key.
  Files not shipped by the kit and `project-vault/` are never touched.
- Kit files that 1.6.0 no longer ships are removed when unmodified (copy in the printed backup); modified ones are kept
  and reported (exit 2) for manual removal.
- Start a NEW session afterwards. A running session (including the desktop app) keeps the old configuration.

## Vault v2 (schema 2)

Optional note fields `depends_on` and `priority`; status `queued`; `vault_ctl.py queue [--write-view]` derives
ready/waiting/conflict state and writes `views/queue.md`; append-only `events/events.jsonl`; `.vault-schema` marker.
A 1.5.0 vault migrates lazily at the next session start (adds the marker and folders, one commit); schema 1 notes stay
valid. Nothing is paused automatically. See `VAULT.md`.

## Deferred (not in 1.6.0)

Cloud inference (Gemini/Groq; needs your decision on the Gemini access path, credentials via environment variables
only), Vault MCP and shadow mode, agentctl/telemetry/extra eval groups, batches, leases, timeline, JSON export, schemas.

## Rollback

`git revert` the upgrade commit, or restore the backup directory printed by `--apply`.
