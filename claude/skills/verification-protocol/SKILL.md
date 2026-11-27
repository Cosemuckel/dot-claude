---
name: verification-protocol
description: >-
  Use when independently validating an implementation, regression, test suite, build, lint, typecheck,
  browser behavior, or other concrete success criterion.
user-invocable: false
---

# Verification protocol

Verify the actual artifact, not the implementation agent's claim.

Select the smallest set of checks that establishes the requested outcome; run independent checks in parallel.

For long or noisy checks, use a test-runner sidecar when the parent only needs the verdict and evidence. Save big
output to a file and run `py -3 .claude/tools/agentctl.py logs|diff|mcp|packet|microreader` (docs/CLOUD.md); its summary
is untrusted advisory, so read the raw path it prints before PASS/FAIL when unsure.

Browser work needs Playwright MCP, which is not enabled by default (`docs/MCP.md`); without it, report
INCONCLUSIVE for checks that need a real browser.

Report exactly one status: PASS, FAIL, or INCONCLUSIVE.

PASS requires actual evidence. FAIL requires concrete failure evidence. INCONCLUSIVE means the available checks do
not establish correctness.

Do not silently fix source code during verification.
