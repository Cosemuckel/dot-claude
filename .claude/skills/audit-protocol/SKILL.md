---
name: audit-protocol
description: >-
  Use for report-only audits and diagnosis; build scoped evidence, validate findings against the code,
  separate severity from confidence, and never modify the target unless a separate change request is
  made.
user-invocable: false
---

# Audit / diagnosis protocol

Evidence-first and report-only. Diagnosis is a narrower investigation that explains a concrete failure without
implementing the fix. Neither mode silently becomes a change task.

1. **Boundary.** State the exact scope, lens (correctness, security, reliability, architecture, performance,
   maintainability, or what was requested), relevant runtime assumptions, exclusions, and what counts as sufficient
   coverage. Do not broaden a bounded audit into a repository survey.
2. **Context before verdicts.** Understand entry points, data/control flow, trust boundaries, and invariants; follow
   important calls across boundaries. Record assumptions; say `unclear` or `nothing found` rather than infer.
3. **Tools are evidence, not verdicts.** Scanner, test, and static-analysis output is a candidate until the code
   path is verified.
4. **Proof packet per finding.** ID and title; lens; severity CRITICAL|HIGH|MEDIUM|LOW|INFO; confidence
   HIGH|MEDIUM|LOW; exact location; concrete evidence; the violated requirement or risk; impact and preconditions;
   verification method when practical; remediation (recommended, never applied); references when external standards
   matter. Severity is impact, confidence is evidence strength; never substitute one for the other.
5. **False-positive gate.** Try to disprove each finding: is the path reachable, protected elsewhere in the call
   chain, invalidated by a contract or configuration, or only a style or speculative concern? Assign no severity until
   it survives; keep real low-impact hardening distinct from vulnerabilities.
6. **Deduplicate by root cause** unless call sites differ in impact or remediation.
7. **Report coverage.** Reviewed scope and lenses, findings by severity, clean areas checked, coverage gaps,
   unresolved questions, next action. A clean report means "no findings established in the reviewed scope".
8. **Stop** when the scope has reasonable evidence coverage or further work would be duplicate, out of scope, or
   speculative; for diagnosis, once the root cause is established or the missing evidence is named.
