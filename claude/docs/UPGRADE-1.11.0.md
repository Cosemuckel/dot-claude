# Upgrade notes - 1.11.0 (ROADMAP-only vault)

## Removed
- The Task/Issue (`T-xxxx`/`I-xxxx`) system, the Overview tracker, the queue and its `views/queue.md`, `events/events.jsonl`
  logging, and cloud note triage in the vault (`suggest`). Removed `vault_ctl` commands: `next-id`, `new` for issues/tasks,
  `tracker`, `queue`, `log-event`, `suggest`, and the flags `--parent`, `--priority`, `--milestone`, `--write-scope`.
- Keeper op `begin`. Ops are now `sync|roadmap|plan|wave Mn|finish Mn|update` (cap 16 per prompt, unchanged).
- Per-milestone `milestones/` notes and the frontmatter fields `dissected` and `parents`.

## Added
- Schema 4: `ROADMAP.md` is the single source. Milestone list (`<!-- milestones:start/end -->`), generated dependency matrix
  (`<!-- matrix:start/end -->`, capped at 60 nodes), then one appended `<!-- Mn:start/end -->` block per dissected M
  (`### WPs`, `### Graph`, `### Log`); an M is dissected exactly when its block exists.
- `vault_ctl`: `new-m -m "Title" [--mtype] [--series] [--depends-on]`, `dissect Mn`, `m-set Mn --status
  planned|in-progress|blocked`. Kept: `ensure`, `status`, `diff`, `commit`, `log`, `open`, `wp-check`, `wp-ready`, `wp-set`,
  `roadmap`, `finish Mn`, `session-start`, `prompt-check`.
- Session start prints the `VAULT:` header, `M-ACTIVE: Mn status title` per active M, and `NEXT-M:`.

## Behavior
- A big user request becomes a new Milestone; tester/audit findings too big for an inline fix also become new Milestones
  (fix/perf `M1000+`, else the normal series). TRIVIAL/SMALL requests skip the vault flow.
- Planner output: M proposals (title, mtype, 3-line scope, depends_on) and the WP table; no `parent`/`source` field.
- Commit messages: `claude(roadmap)`, `claude(plan)`, `claude(wave)`, `claude(done): Mn`.
- Voice rule in `CLAUDE.md` and every agent: say "dispatching `<agent-type>`" (subagents included), never "I have launched
  an agent".
- `cloud_infer` stays; it now serves `agentctl` only.

## Migration
Lazy, at session start, only when the vault is clean: schema 3 `milestones/` notes are folded into `ROADMAP.md` and moved to
`archive/schema3/milestones/` (never deleted; commit `claude(migrate): vault schema 4`). Old `tasks/`, `issues/`,
`views/queue.md`, `events/events.jsonl`, and `Overview.md` stay as read-only history that no tool reads. Fresh vaults seed
`Overview.md` as prose only.

## Upgrading
`kit_upgrade --check`, then `--apply`. If you have uncommitted vault edits, the migration waits until the vault is clean.
