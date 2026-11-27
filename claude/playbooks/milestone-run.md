# Milestone run playbook

For a big user request (MODERATE/COMPLEX CHANGE work) and for findings from testers or audits that are too big to fix
inline. TRIVIAL/SMALL requests skip this flow. Procedure details live in `orchestrator.md`; rules in the
`milestone-planning` and `roadmap-protocol` skills. The plan is the project-root `ROADMAP.md`; other plans and design
documents go in the project's `docs/`. `planning-lead` dispatches `roadmap-writer` for `add`/`plan Mn` and returns only a count plus one sentence per M/WP
(no tables); the main session dispatches it for `mark Mn` (header `ROADMAP OP:`; cap 16 per prompt, budget-exempt);
no other lead does. Checkpoints:

1. FORMULATE: `planning-lead` forms M proposals (title, mtype, 3-line scope, depends_on) and records them via writer `add`;
   it returns the M count and one sentence per M.
   Oversized findings become new Milestones (fix/perf `M1000+`, else the normal series), never fixed inside the running M.
2. DISSECT at M start (deps done): `planning-lead` builds the WP table and records it via writer `plan Mn` (one retry on
   validator errors); it returns the WP count and one sentence per WP.
3. WAVE LOOP: main's writer `mark Mn` returns the ready set (`READY:` lines); dispatch it in parallel, one lead per WP
   (build -> `implementation-lead`; review -> `audit-lead` or `testing-lead`; read -> `micro-reader` or research; only WPs
   without mutual deps run in parallel). Each handoff carries the WP row and `check-depth`. Start a WP only if remaining
   budget >= `calls`. Per WP, linear and never nested: lead does the work and returns to main ("impl done", files, what to
   test); if a test is needed MAIN dispatches `testing-lead` (surface for build WPs, full only for the final review/full WP;
   implementers never test or dispatch testers); the tester returns to main; main's writer `mark Mn done: WPk`, keeping a
   brief test result (audit WPs: where the report sits). Repeat with the next ready set until all are done.
   Independent Ms (no deps, disjoint write scopes) may run in parallel within the prompt budget.
4. WP failure: same lead, concrete failure, remaining budget; still failing after one rework -> WP `blocked`.
5. Completion: all WPs done/dropped and the final `review/full` PASS -> main's writer `mark` sets the M done; otherwise
   `blocked`. Main reports what was done and, where useful, reads the audit reports and summarizes them.
6. Budget out: report remaining ready WPs; the user's "continue" resumes from `ROADMAP.md` with a fresh budget.
