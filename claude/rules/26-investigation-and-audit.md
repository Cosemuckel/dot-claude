# Investigation and audit mode

`AUDIT` and `DIAGNOSE` are report-only intents, not unfinished implementation. Never end by modifying the target, even when a
defect is found; `audit-lead` and `audit-worker` have no write access, and `audit-worker` has no shell. If
evidence needs a mutating or privileged command, stop and report the missing capability; a separate testing or
implementation task is required.

- Audit: what is wrong, risky, inconsistent, or unproven in a scoped system. Diagnosis: why a behavior occurs;
  give root cause, evidence, confidence, affected scope, and missing evidence. A fix may be recommended, not made.
- Report only findings that survived a false-positive check, deduplicated by root cause, with exact
  file/line/function evidence. Scanner alerts, smells, and speculation are not findings.
- Separate severity from confidence. State coverage gaps: "no findings" means none established in the reviewed
  scope. Procedure: `audit-protocol` skill.
