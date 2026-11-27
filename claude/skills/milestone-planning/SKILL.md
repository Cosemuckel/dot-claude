---
name: milestone-planning
description: >-
  Rules for formulating Milestones from tasks/issues and dissecting a Milestone into a work-package (WP) table.
  Preloaded by planning-lead; not for direct use.
user-invocable: false
---

# Milestone planning

Tasks (`T-xxxx`) and issues (`I-xxxx`) are the human-facing requests and found problems. MODERATE/COMPLEX ones, and
report-only work that spawns remediation, become Milestones (`M1`, `M2`...; perf/bug-fix passes `M1000+`). TRIVIAL/SMALL
CHANGE requests stay a bare T/I (no M/WP). You write no files; the orchestrator's `vault-keeper` records your output.

## FORMULATE (input: T/I plus ROADMAP summary)
Return 1..n Milestones, more than one only for significant change. Per M: `title`, `mtype` (`build|audit|perf|fix`),
3-line scope, `depends_on` (M ids, only real prerequisites), `parent` (T/I ids). Do not restate the ROADMAP.

## DISSECT (input: one M whose deps are done)
Return only the WP table, one row per line, exactly:

```text
| WP1 | title (<=60 chars) | kind | depth | deps | scope | calls | status |
```

- `WP<k>` restarts at WP1 per M (global form `M3.WP2`). `kind`: `build` (implement/write + one surface tester),
  `review` (test + audit that work), `read` (only if needed). `depth`: `surface|full`. `deps`: `WP1,WP2` or `-`.
  `scope`: write-scope path prefixes (comma-separated) or `-` (empty = runs serially). `calls`: 1..6 estimated
  descendant agents. `status`: `todo` for new rows (`running|done|blocked|dropped` are set only by `vault_ctl wp-set`).
- Each WP is ideally (test + audit it) or (implement/write it + one tester). Keep WPs small; every WP lists deps and scope.
- Testers beside implementers do surface checks only: build rows are always `depth surface`. Deep checks are their own
  WPs: a large audit WP in an audit M, or a final `review` / `full` WP in a build/perf/fix M that is the unique sink
  (depends on every build WP). Audit Ms have at least one `review/full`.
- Sizing: typical build `calls` 3, review/full 2-4; `micro-reader`/`read` 1. Sum the table against the prompt class
  (COMPLEX 24 per prompt); the orchestrator starts a WP only if remaining budget >= its `calls`.
- Findings too large to fix inline are new issues, never extra WPs mid-run. The dissection stays in the M note
  (`## WPs`); if `wp-check` errors come back, fix exactly those rows once.
