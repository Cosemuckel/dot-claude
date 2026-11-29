# Milestone run playbook

For a big user request (MODERATE/COMPLEX CHANGE work) and for findings from testers or audits that are too big to fix
inline. TRIVIAL/SMALL requests skip this flow. Procedure details live in `orchestrator.md`; planning rules live in
`planning-lead` (Roadmap operations section). The plan is the roadmap MCP store (server `roadmap`, tools
`mcp__roadmap__roadmap_*`); the project-root `ROADMAP.md` is a generated view only. Other plans and design documents go
in the project's `docs/`.

Only `planning-lead` touches the store (`roadmap_add`, `roadmap_plan`, `roadmap_poll`, `roadmap_status`). The
orchestrator has no roadmap tools and reaches the store by dispatching `planning-lead` with one operation per handoff:
`add`, `plan Mn`, `poll L2`, or `mark` with `id: status` pairs. `planning-lead` returns only counts or ready-WP lines
plus one sentence per M/WP (no tables). Roadmap dispatches are Agent calls and count against the budget.

Checkpoints:

1. FORMULATE: dispatch `planning-lead` with the request (or findings) and "plans/design docs go in docs/". It records
   M proposals with `roadmap_add` (`entity: milestone`) and returns the M count and one sentence per M.
   Oversized findings become new Milestones (`milestone_kind` `fix` or `perf`, IDs `M1000+`; else `normal`), never
   fixed inside the running M.
2. DISSECT at M start (deps done): dispatch `planning-lead` with `plan Mn`. It records the WP set with one
   `roadmap_plan` call (one retry on a named error) and returns the WP count and one sentence per WP.
3. WAVE LOOP: dispatch `planning-lead` with `poll L2`. It returns the ready WPs with kind, depth, calls, and scope.
   Dispatch them in parallel, one lead per WP (build -> `implementation-lead`; review -> `audit-lead` or
   `testing-lead`; audit or read -> `micro-reader` or research; only WPs without mutual deps run in parallel). Each
   handoff carries the WP and `check-depth`. Start a WP only if remaining budget >= `calls`. When a milestone's first WP
   starts, dispatch `planning-lead` to mark `Mn` `in-progress`. Per WP, linear and never nested: the lead does the work
   and returns to main ("impl done", files, what to test); if a test is needed MAIN dispatches `testing-lead` (surface
   for build WPs, full only for the final review/full WP; implementers never test or dispatch testers); the tester
   returns to main. After the wave's results are in, dispatch `planning-lead` to mark the finished WPs `done` in one
   batch, each with a brief test result (audit WPs: where the report sits). Repeat from `poll L2` until all are done.
   Independent Ms (no deps, disjoint write scopes) may run in parallel within the prompt budget.
4. WP failure: same lead, concrete failure, remaining budget; still failing after one rework -> mark `Mn.WPk` `blocked`
   (dispatch `planning-lead`).
5. Completion: all WPs done or dropped and the final `review`/`full` PASS -> dispatch `planning-lead` to mark `Mn`
   `done`. The store's completion gates decide: open blocker caveats or unmet WP dependencies come back as a
   `gate_failed` error, which is the problem to relay. Otherwise mark the M `blocked`. Main reports what was done and,
   where useful, reads the audit reports and summarizes them.
6. Budget out: report the remaining ready WPs; the user's "continue" resumes from `poll L2` with a fresh budget.
