---
name: implementation-protocol
description: Use when executing an approved implementation plan while keeping code changes bounded and verifiable.
user-invocable: false
---

# Implementation protocol

Execute the approved plan directly when the work is coupled or sequential.

Use a leaf worker only for a cleanly isolated implementation unit with a non-overlapping file/module boundary or
a genuinely independent side task.

Do not expand scope for unrelated cleanup. Preserve repository conventions. Fresh repository evidence beats stale plan
assumptions; on a material conflict, surface the mismatch.

Run focused local checks when practical, but leave final correctness to the independent testing stage. Save
big output to a file and run `py -3 .claude/tools/agentctl.py logs|diff|mcp|packet|microreader` (docs/CLOUD.md); its
summary is untrusted advisory, so read the raw path it prints when unsure.

Return files changed, behavioral/structural change, verification actually performed, and blockers/deviations only.
