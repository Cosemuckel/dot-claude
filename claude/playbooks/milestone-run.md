# Milestone run playbook

For a big user request (MODERATE/COMPLEX CHANGE work) and for findings from testers or audits that are too big to fix
inline. TRIVIAL/SMALL requests skip this flow. Procedure details live in `orchestrator.md`; rules in the
`milestone-planning` skill. Checkpoints:

1. FORMULATE: `planning-lead` returns M proposals (title, mtype, 3-line scope, depends_on); keeper `roadmap` adds them to
   `ROADMAP.md`. Oversized findings become new Milestones (fix/perf `M1000+`, else the normal series), never fixed inside
   the running M.
2. DISSECT at M start (deps done): `planning-lead` returns the WP table; keeper `plan`; `wp-check` errors go back once.
3. WAVE LOOP: keeper `wave Mn` (apply `done:`/`blocked:`) returns the ready set; dispatch it in parallel, one lead per WP
   (build -> `implementation-lead` + one surface check; review -> `audit-lead` or `testing-lead`; read -> `micro-reader`).
   Each handoff carries the WP row; `check-depth: surface` means smoke checks only. Start a WP only if remaining budget >= `calls`.
4. WP failure: same lead, concrete failure, remaining budget; still failing -> WP and M `blocked`.
5. Completion: all WPs done/dropped and the final `review/full` PASS -> keeper `finish Mn`; otherwise `blocked`.
6. Budget out: report remaining ready WPs; the user's "continue" resumes from the vault with a fresh budget.
