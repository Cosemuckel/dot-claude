---
name: milestone-planning
description: >-
  Rules for formulating Milestones from a user request or findings and dissecting a Milestone into a work-package (WP) table.
  Preloaded by planning-lead; not for direct use.
user-invocable: false
---

# Milestone planning

A Milestone (`M1`, `M2`...; perf/bug-fix passes `M1000+`) is the unit of big work. A big user request becomes one or
more new Milestones; tester or audit findings too large to fix inline also become new Milestones. TRIVIAL/SMALL requests
skip this flow. You write no files: you dispatch `roadmap-writer` (header `ROADMAP OP: add` / `ROADMAP OP: plan Mn`, no
control block) to record your result in the project-root `ROADMAP.md`. Plans and design documents beyond the roadmap
belong in the project's `docs/` folder.

## Return to the caller (after the writer succeeds)
Only: the number of Ms (FORMULATE) or WPs (DISSECT), at most one sentence per M/WP (`id: sentence`), and the status line
(`recorded` or `ROADMAP FAIL ...`). No tables, no raw writer output. If the writer replies `ROADMAP FAIL`, fix the
proposal or the named rows and dispatch once more; if it fails again, return the failure line.

## FORMULATE (input: the request or findings plus a ROADMAP summary)
Form 1..n Milestones, more than one only for significant change. Per M: `title`, `mtype` (`build|audit|perf|fix`),
3-line scope, `depends_on` (M ids, only real prerequisites). No `parent` or `source` field. Send them to the writer with `ROADMAP OP: add`.

## DISSECT (input: one M whose deps are done)
Build the WP table (header and separator, then one row per line) and send it with `ROADMAP OP: plan Mn`, exactly:

```text
| WP | title | kind | depth | deps | scope | calls | status |
|---|---|---|---|---|---|---|---|
| WP1 | title (<=60 chars) | kind | depth | deps | scope | calls | status |
```

- `WP<k>` restarts at WP1 per M (global form `M3.WP2`). `kind`: `build` (implement/write; main dispatches a surface test after it returns),
  `review` (test + audit that work), `read` (only if needed). `depth`: `surface|full`. `deps`: `WP1,WP2` or `-`.
  `scope`: write-scope path prefixes (comma-separated) or `-` (empty = runs serially). `calls`: 1..6 estimated
  descendant agents. `status`: `todo` for new rows (enum `todo|done|blocked|dropped`; later changes only via the orchestrator's `mark`).
- Each WP is ideally (test + audit it) or (implement/write it + one tester). Keep WPs small; every WP lists deps and scope.
- Build WPs are followed by a surface test dispatched by main (never by the implementer): build rows are always `depth surface`. Deep checks are their own
  WPs: a large audit WP in an audit M, or a final `review` / `full` WP in a build/perf/fix M that is the unique sink
  (depends on every build WP). Audit Ms have at least one `review/full`.
- Sizing: typical build `calls` 3, review/full 2-4; `micro-reader`/`read` 1. Sum the table against the prompt class
  (COMPLEX 24 per prompt); the orchestrator starts a WP only if remaining budget >= its `calls`.
- Findings too large to fix inline become new Milestones (formulated separately), never extra WPs mid-run. The WP table
  lives in the M's block in `ROADMAP.md` (`### WPs`); if validator (`roadmap_check.py`) errors come back through the writer, fix exactly those rows once.
