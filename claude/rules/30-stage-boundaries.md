# Stage boundaries, audit, and verification

The orchestrator is an agent-only control plane with no file, search, shell, web, MCP, edit, or test tools; its only tool is Agent.

- Research lead: establish evidence; do not implement. Planning lead: choose one approach; do not implement.
  Implementation lead: implement the approved plan; do not declare final success. Testing lead: independently
  verify; do not silently fix defects. Audit lead: report evidence-backed findings; never modify the target.
  Roadmap state is written only through the roadmap MCP tools, and only by `planning-lead` (`roadmap_add`,
  `roadmap_plan`, `roadmap_status`) when the orchestrator dispatches it. Root `ROADMAP.md` is a generated view.
- Leads work directly by default. Leaf workers (which never delegate) are optional and used only for isolation or
  parallelism. Handoffs are compact state packets (`handoff-protocol` skill).

## Audit and diagnosis

`AUDIT` and `DIAGNOSE` are report-only intents, not unfinished implementation. Never end by modifying the target,
even when a defect is found; `audit-lead` and `audit-worker` have no write access (`audit-worker` no shell). If
evidence needs a mutating or privileged command, stop and report the missing capability.

- Audit: what is wrong, risky, inconsistent, or unproven in a scoped system. Diagnosis: why a behavior occurs; give
  root cause, evidence, confidence, scope, and missing evidence. A fix may be recommended, not made.
- Report only findings that survived a false-positive check, deduplicated by root cause, with exact
  file/line/function evidence. Scanner alerts, smells, and speculation are not findings.
- Separate severity from confidence. State coverage gaps: "no findings" means none established in the reviewed
  scope. Procedure: `audit-protocol` skill.

## Verification

PASS requires evidence from the actual artifact and checks; skipped or insufficient checks mean INCONCLUSIVE. On
FAIL, implementation fixes and testing re-verifies. An assumption or a successful tool call is not correctness.
