# Milestone run playbook

For MODERATE/COMPLEX CHANGE work and report-only work that spawns remediation. TRIVIAL/SMALL CHANGE requests record a
T/I only (the user may veto this shortcut). Procedure details live in `orchestrator.md`; rules in the `milestone-planning`
skill. Checkpoints:

1. Request filed (`begin` -> T/I). Oversized findings become new I notes (`begin --parent`), never fixed inside the M.
2. FORMULATE: `planning-lead` returns M proposals; keeper `roadmap` creates the notes and ROADMAP.
3. DISSECT at M start (deps done): `planning-lead` returns the WP table; keeper `plan`; `wp-check` errors go back once.
4. WAVE LOOP: keeper `wave Mn` (apply `done:`/`blocked:`) returns the ready set; launch it in parallel, one lead per WP
   (build -> implementation-lead + one surface check; review -> audit-lead or testing-lead; read -> micro-reader). Each
   handoff carries the WP row; `check-depth: surface` means smoke checks only. Start a WP only if remaining budget >= `calls`.
5. WP failure: same lead, concrete failure, remaining budget; still failing -> WP and M `blocked`.
6. Completion: all WPs done/dropped and the final `review/full` PASS -> keeper `finish Mn`; otherwise `blocked`.
7. Budget out: report remaining ready WPs; the user's "continue" resumes from the vault with a fresh budget.
