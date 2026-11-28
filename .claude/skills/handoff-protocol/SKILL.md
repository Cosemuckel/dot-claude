---
name: handoff-protocol
description: >-
  Use when an agent must delegate work or return a result to another stage; produce the smallest
  useful handoff packet.
user-invocable: false
---

# Handoff protocol

A handoff is a state packet, not a transcript.

## Delegating

The child starts with none of your context. Send only:
- objective: the exact task and required output; the intent (`CHANGE`, `DIAGNOSE`, `AUDIT`, `QUESTION`) when it
  limits allowed work;
- paths: files, symbols, tests, or commands to start from, as references rather than pasted contents;
- acceptance criteria: the observable done-when;
- constraints that matter: boundaries that must hold and hard prohibitions only;
- prior failures: approaches tried and why they failed, failing tests, blockers, evidence that rules out a path.

Prefer positive instructions ("inspect X", "return Y"). Never forward logs, file dumps, search transcripts, rejected
hypotheses, or your own reasoning. Say what not to return.

## Returning

Remove everything the caller did not ask for; keep only facts, decisions, evidence locations, constraints,
blockers, and verification the next stage needs.

## Stage packets

- Research to planning: findings, evidence locations/sources, constraints, unresolved uncertainty.
- Planning to implementation: one approach, files, ordered steps, invariants, verification criteria, risks.
- Implementation to testing: files changed, behavior change, checks run, blockers and deviations.
- Testing to orchestrator: PASS, FAIL, or INCONCLUSIVE; checks run; evidence for the status; blockers.
