# Project vault

The project vault is an Obsidian-compatible folder, `project-vault/`, at the project root. It holds one plan file,
`ROADMAP.md`, listing the Milestones Claude works on, and lets you steer Claude by editing it. Protocol for Claude:
`.claude/agents/orchestrator.md` and the `vault-protocol` skill. Mechanics: `.claude/hooks/vault_ctl.py` (stdlib Python, launched with `py -3`).

## How it is stored

- The vault is a `git worktree` of a dedicated branch named `obsidian`. Your branch, index, and HEAD are never touched.
  `/project-vault/` is added to the repository-local `.git/info/exclude`; no tracked file is edited.
- Not a git repository (or no commits yet): the vault becomes its own small nested repository on branch `obsidian`
  (excluded from a host repository via `.git/info/exclude` when there is one).
- git not installed: a plain folder with seed files. Changes (including deletions) are detected by content hash against a
  `.vault-manifest.json` written at each sync; a missing or corrupt manifest reads as dirty. There is no history.
- `CLAUDE_VAULT_DISABLE=1` in the environment turns the feature off completely (hooks report `VAULT: disabled`).

## Using it

1. Open the folder `project-vault` in Obsidian (File > Open vault).
2. Add free-text bullets under `## user-new` in `Inbox.md`. At the next prompt Claude turns each into a planned
   Milestone in `ROADMAP.md` and moves the bullet under `## processed` as `- -> M7`. A bullet that starts with `? ` is
   waiting for your clarification.
3. You may edit `ROADMAP.md` prose, the milestone list, and WP rows. Your edits are snapshot-committed first; if you
   change a dissected Milestone's WP rows, Claude re-validates them and reports `PLAN-CHANGED`.

## ROADMAP.md (schema 4)

Big requests become Milestones (`M1`, `M2`...; `M1000+` for perf/fix passes). Findings from testers or audits that are
too big for an inline fix also become new Milestones. TRIVIAL/SMALL requests skip the vault flow. There are no per-request notes. `ROADMAP.md` is the single source, top to bottom:

- your prose;
- the milestone list between `<!-- milestones:start -->` and `<!-- milestones:end -->`:
  `| id | title | mtype | status | depends_on | scope | WPs |` (`mtype` build/audit/perf/fix; `status`
  planned/in-progress/blocked/done/dropped);
- a generated dependency matrix between `<!-- matrix:start -->` and `<!-- matrix:end -->` (`x` = row depends on column,
  capped at 60 nodes);
- one block per dissected Milestone, appended at the bottom between `<!-- Mn:start -->` and `<!-- Mn:end -->`:
  `## Mn Title`, `### WPs`, `### Graph` (Mermaid), `### Log`. A Milestone is dissected exactly when its block exists.

Each WP row, one per line:

```text
| WP1 | title<=60 | kind | depth | deps | scope | calls | status |
```

`kind` build/review/read, `depth` surface/full, `deps` `WP1,WP2` or `-`, `scope` write-scope prefixes or `-` (serial),
`calls` 1..6 estimated agents, `status` todo/running/done/blocked/dropped. WP ids restart per Milestone (global
`M3.WP2`). Statuses and generated regions are never hand-edited; `vault_ctl.py` does it:
`new-m -m "Title" [--mtype T] [--series normal|fix] [--depends-on M1,M2]`, `dissect Mn`, `wp-check Mn [--write]`,
`wp-ready Mn` (JSON), `wp-set Mn.WPk[,...] --status S`, `m-set Mn --status planned|in-progress|blocked`,
`roadmap [--write]`, `finish Mn [--status done|dropped]`. Keeper ops: `sync`, `roadmap`, `plan`, `wave Mn`, `update`,
`finish Mn`. Wave state lives in the vault, so a new prompt ("continue") resumes where the last budget ended.
`vault-keeper` calls are capped at 16 per prompt (`VAULT_CALL_CAP`). Flow: `orchestrator.md`; planning rules:
`milestone-planning` skill.

## Schema 4 migration

`.vault-schema` holds `4`. A schema 3 vault is upgraded lazily, only when it is clean: `milestones/` notes are folded into
`ROADMAP.md` and moved to `archive/schema3/milestones/` (never deleted; commit `claude(migrate): vault schema 4`).
Old `tasks/`, `issues/`, `views/queue.md`, `events/events.jsonl`, and `Overview.md` stay in place as read-only history that
no tool reads. Fresh vaults seed `Overview.md` as prose only.

## Do not enable an Obsidian Git auto-commit plugin

Claude ends every operation that wrote anything with one commit and never leaves the vault dirty, so any
uncommitted change in the vault is treated as your edit and is snapshot-committed (author `vault-user`) before
anything else happens. An auto-commit plugin would race with this and
blur who changed what.

## Git recovery

All history is on branch `obsidian`.

```text
git log obsidian --oneline                  # full history (or: git -C project-vault log)
git show obsidian~3:ROADMAP.md              # an older version of the roadmap
git -C project-vault revert <commit>        # undo one commit without rewriting history
```

If you delete the `project-vault` folder, the next session re-creates it from the `obsidian` branch (state
`reattached`) with full history. Claude never resets, cleans, or rewrites the vault.

## Hook context lines

SessionStart and UserPromptSubmit add a `VAULT:` line to Claude's context: `clean`, `dirty (n files: ...)`,
`disabled`, or `unavailable (<reason>)`; SessionStart also lists `M-ACTIVE: Mn status title` per active Milestone and
`NEXT-M:`. Hooks never block a session; failures show up as `unavailable`.

Manual use (from the project root): `py -3 .claude/hooks/vault_ctl.py status|diff|log|open|ensure|roadmap`.
