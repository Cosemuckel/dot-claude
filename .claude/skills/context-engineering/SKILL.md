---
name: context-engineering
description: Use when a Claude Code session, CLAUDE.md, rules, skills, handoffs, or agent graph is becoming noisy, expensive, or overconstrained.
disable-model-invocation: true
user-invocable: true
---

# Context engineering

Treat context as a working resource, not a permanent transcript.

## Diagnose the shape of the context

Identify which material is actually load-bearing:
- current user objective;
- repository facts and exact references;
- active constraints and contracts;
- unresolved decisions;
- verification evidence.

Remove stale debugging, repeated explanations, raw logs, and duplicated policy.

Big test logs, diffs, or saved MCP output: write to a file, then `py -3 .claude/tools/agentctl.py
logs|diff|mcp|packet|microreader ...` (Bash roles only). The summary is UNTRUSTED advisory; critical lines are verbatim
and the raw path is printed. Read the raw when the summary is thin or odd. Local by default; cloud only if opted in.

## Choose the right context reset

Use `/rewind` when a direction failed but earlier evidence remains useful.

Use `/compact` when the same task must continue but the session has accumulated stale or noisy context.

Use `/clear` for a genuinely new task and restart from a concise brief.

Use a subagent when the next activity will produce a lot of intermediate output that the parent only needs as a
conclusion.

## Tune the instruction stack

Keep `CLAUDE.md` lightweight: gotchas and invariants in rules, procedures in skills, isolated side work in
subagents, deterministic enforcement in hooks. Prefer one authoritative instruction over near-duplicates.

When a model succeeds without a guardrail, remove it and keep only a deterministic or capability-level boundary. When
it fails because behavior is under-specified, add one concrete success criterion or example, not a large rule set.

## Handoffs and fresh sessions

Delegation packets follow `handoff-protocol`. The orchestrator offers a fresh session at MODERATE/COMPLEX stage
boundaries or after about 8 agent returns, saving a state summary (at most 40 lines) to
`.claude/.session/handoff.md`; `/clear`, then start with `resume from .claude/.session/handoff.md` (see
`agents/orchestrator.md`, Session handoff).
