# Stage boundaries, handoffs, and verification

The orchestrator is an agent-only control plane with no file, search, shell, web, MCP, edit, or test tools.

- Research lead: establish evidence; do not implement. Planning lead: choose one approach; do not implement.
  Implementation lead: implement the approved plan; do not declare final success. Testing lead: independently
  verify; do not silently fix defects. Audit lead: report evidence-backed findings; never modify the target.
  `vault-keeper`: leaf writing only `project-vault/` notes.
- Leads may delegate large workloads to leaf specialists, which never delegate. Narrow file analysis goes to a
  narrow worker.

## Handoffs

State the task, required output, constraints, and what not to return; pass paths, facts, blockers, and open
decisions, never transcripts (`handoff-protocol` skill).

- Research to planning: facts, evidence locations, constraints, uncertainty.
- Planning to implementation: one approach, files, ordered steps, invariants, verification criteria, risks.
- Implementation to testing: files changed, behavior change, checks done, blockers and deviations.
- Testing to orchestrator: PASS, FAIL, or INCONCLUSIVE; checks run; the evidence for the status.

## Verification

PASS requires evidence from the actual artifact and checks; skipped or insufficient checks mean INCONCLUSIVE. On
FAIL, implementation fixes and testing re-verifies. An assumption or a successful tool call is not correctness.
