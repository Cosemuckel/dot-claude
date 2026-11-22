---
name: handoff-protocol
description: >-
  Use when an agent must delegate work or return a result to another stage; produce the smallest
  useful handoff packet.
user-invocable: false
---

# Handoff protocol

Include the task intent (`CHANGE`, `DIAGNOSE`, `AUDIT`, or `QUESTION`) when it affects allowed work.

Before returning, remove everything the caller did not ask for. Keep only facts, decisions, evidence,
constraints, blockers, or verification needed by the next stage.

Never paste raw logs, file dumps, search transcripts, rejected hypotheses, or broad recommendations.

Stage packet formats: `.claude/rules/30-stage-boundaries.md`. Every delegation states the exact task, required
output, constraints, and what not to return.

## Task contract

For non-trivial delegated work use only the relevant fields; never fill one with invented detail: objective,
context, scope, constraints, starting state, target state, allowed actions, forbidden actions, done-when, stop
conditions, and handoff (failed approaches and blockers). Prefer positive instructions ("inspect X", "return Y");
use prohibitions only for hard boundaries.

## Prior failures and blockers

Preserve important negative information:

- approaches already tried;
- why they failed;
- tests that still fail;
- unresolved blockers;
- evidence that rules out a path.

The purpose is to prevent downstream agents from repeating work.

A handoff is a state packet, not a transcript.
