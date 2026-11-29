---
name: roadmap-migration
description: >-
  One-time migration of an old-format root ROADMAP.md into the roadmap MCP store (roadmap.db), with verification and
  handling of the legacy file. Used by implementation-lead when the user asks for the migration; not for planning.
user-invocable: true
---

# Roadmap migration

Moves a legacy root `ROADMAP.md` (milestone list, dependency matrix, one WP table per milestone) into the roadmap MCP
store, then regenerates `ROADMAP.md` as a view of the store. The store is the source of truth afterwards; never edit
the generated file by hand.

Paths below are from the project root. The CLI is `.claude/mcp/roadmap_mcp/mcp/cli.py`; the store is `roadmap.db`.

## Preconditions

1. `roadmap.db` does not exist yet, or it exists and is empty. The importer loads into an empty store only. Check with
   `roadmap_poll` at level `L0`: it must report no milestones. If the store already holds data, stop and report it;
   do not delete `roadmap.db` without the user's confirmation.
2. The legacy file is the root `ROADMAP.md`. If it does not exist, stop and report that there is nothing to migrate; do not
   substitute `.claude/docs/ROADMAP.md`, which is the kit's format template, not project data. Confirm the file is the only
   copy of that content (git history counts as a copy; note the commit it came from). The importer requires the legacy
   markers `<!-- milestones:start -->`/`<!-- milestones:end -->`, `<!-- matrix:start -->`/`<!-- matrix:end -->`, and a
   `<!-- M<n>:start -->`/`<!-- M<n>:end -->` block per milestone with a `### WPs` table.
3. Python 3 is available as `py -3`.

## Steps

1. Keep the legacy file. Copy it, do not move it:
   `cp ROADMAP.md docs/ROADMAP-legacy.md`. The copy is the import input and the audit record; the root file stays
   until step 5.
2. Import from the copy:
   `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py --db roadmap.db import docs/ROADMAP-legacy.md`.
   Expected output: `imported <M> milestones and <W> WPs from <path> at revision <r>`. Exit codes: 1 malformed legacy
   file or non-UTF-8 input; 3 store error (the message carries a JSON error code); 4 unreadable path. The load is a
   single transaction, so a failure leaves the store unchanged. Fix the cause (usually the copied file's format), then
   retry from an empty store (delete `roadmap.db`, `roadmap.db-wal`, `roadmap.db-shm` only after confirming with the
   user that the store is disposable).
3. Verify counts and identity:
   - `<M>` and `<W>` equal the number of `## M<n>` milestone entries and WP rows in the legacy file (count them from
     the copy by reading it; do not trust the importer's own count alone).
   - `roadmap_query` at level `L3` lists every milestone ID from the legacy file with its status and title, and every WP
     ID; no ID is missing or extra.
   - Dependencies: every `depends_on` in the legacy file appears in the store; `roadmap_poll` at `L2` returns the same
     ready WP set that a reader of the legacy file would derive for the first wave.
4. Round-trip check: `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py --db roadmap.db export-json -o <scratch-file>` must exit 0
   and its milestone and WP counts must match step 2. Write the export to a scratch file outside the repository and delete
   it after the check; leave no temp artifacts in the project.
5. Regenerate the view: `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py --db roadmap.db export-md -o ROADMAP.md`. Layout and
   matrix formatting differ from the legacy file; that is expected. Content differences (status, title, dependency,
   WP row) are not expected and mean the migration failed verification.
6. Report: counts before and after, the legacy copy path, the export path, and whether the root `ROADMAP.md` was
   overwritten. Do not commit unless the user asks.

## Handling the legacy file

- `docs/ROADMAP-legacy.md` is kept as the archive. Do not delete it in the migration; the user decides.
- The root `ROADMAP.md` is replaced in step 5 only after step 3 passes. Overwriting it is recoverable from git, but
  confirm with the user first if the file has uncommitted changes.
- Never write the legacy format back into the store by hand, and never keep two sources of truth: after migration,
  change milestones and WPs only through `roadmap_add`, `roadmap_plan`, `roadmap_status`, and `roadmap_caveat`.

## Failure handling

- Malformed legacy file (exit 1): report the line the importer names; fix the copy only, not the store.
- Store error (exit 3, e.g. `migration_refused` for a newer schema): stop; the store was not opened read-write.
- Count or ID mismatch at step 3: stop before step 5; report the exact missing or extra IDs. Do not patch the store
  with ad hoc writes to make counts match; re-import from an empty store after fixing the input.
