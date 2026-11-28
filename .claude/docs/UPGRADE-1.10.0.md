# Upgrade notes - 1.10.0 (Milestones and work packages)

## Added
- Milestones (`milestones/M<n>-slug.md`) and `ROADMAP.md` in the vault, above the T/I notes. WP table in `## WPs`; statuses
  change only through `vault_ctl.py` (`wp-check`, `wp-ready`, `wp-set`, `roadmap`, `new --kind milestone`, `finish Mn`).
- Keeper ops `roadmap`, `plan`, `wave Mn`, `finish Mn`; `vault-keeper` cap raised 8 -> 16 per prompt.
- Skill `milestone-planning` (preloaded by `planning-lead`), playbook `milestone-run`, orchestrator "Milestones" section.
- Tone line in `CLAUDE.md` and every agent; WP-row/`check-depth: surface` line in the leads.

## Behavior
- TRIVIAL/SMALL CHANGE requests record only a T/I (no M/WP); MODERATE/COMPLEX are formulated into Milestones and run in
  parallel waves. A WP starts only if remaining budget >= its `calls`; "continue" resumes from the vault.

## Model table
- Changed: research-lead and testing-lead -> haiku/high; implementation-worker -> haiku/high; plan-worker -> sonnet/low;
  audit-worker -> sonnet/medium. Others unchanged. Full table: `docs/MODEL-AND-CONTEXT.md`; asserted by `structural_check`.
- `implementation-worker` stops after the same failure twice and returns to the lead; `implementation-lead` then takes
  over or re-scopes instead of re-dispatching unchanged.
- Milestone formulation field `source` renamed `parent` (matches `vault_ctl --parent`).

## Size
- Always-loaded context stays under 8,000 bytes (`00-core` trimmed to pay for the new lines).

## Upgrading
`kit_upgrade --check`, then `--apply`. Existing vaults need no migration; milestone folders are created on first use.
