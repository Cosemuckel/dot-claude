# Task sizing and delegation budgets

Before the first agent call, give each request one intent (`CHANGE`, `DIAGNOSE`, `AUDIT`, `QUESTION`) and one class.
Intent selects the workflow; class sets the budget of descendant agent calls per user prompt.

| Class | Typical work | Budget | Research | Planning | Fan-out |
|---|---|---:|---|---|---|
| TRIVIAL | narrow fact, tiny deterministic edit | 4 | forbidden | forbidden | one path |
| SMALL | bounded local or multi-file change, known stack | 6 | forbidden; one `micro-reader` only for a named blocking fact | forbidden | one path at a time |
| MODERATE | cross-cutting change, real ambiguity or integration | 12 | allowed when material | allowed when it changes direction | independent work only |
| COMPLEX | large, risky, multi-system, uncertain | 24 | allowed, bounded | allowed, bounded | independent work only |

Every descendant call counts; direct tool use inside a lead does not.
`vault-keeper` calls are exempt: they carry a `VAULT OP: sync|begin|update|finish` header instead of the control
block, with a separate cap of 8 per prompt (`28-project-vault.md`).

## Control block

Every `Agent` handoff includes:

```text
ORCHESTRATION CONTROL
class: TRIVIAL | SMALL | MODERATE | COMPLEX
budget_before: <integer>
budget_after: <integer>
purpose: <one sentence>
research: forbidden | exception-only | allowed
```

`budget_after` = `budget_before` - 1. The fields are a ledger; the deterministic runtime guard counts accepted
calls per Claude Code `prompt_id` and is the source of truth. Siblings in parallel Agent calls may share a
`budget_before`. Never raise, reset, or omit the class or budget; when the guard reports exhaustion, stop spawning.

## Proportionality

- TRIVIAL: no `research-lead`, `planning-lead`, playbook, or parallel workers. SMALL: no `research-lead` or
  `planning-lead`.
- MODERATE and COMPLEX: each extra agent must add context isolation, independent work, or fresh verification.
- Research is opt-in, not a ritual: name the uncertainty it resolves and the decision that depends on it.
  Skip planning when the path is obvious.
- Parallel Agent calls only for independent work with no shared writes; same-file edits stay in one context.
- A failure or retry grants no new budget; spend the remainder fixing the concrete failure. Stop once the outcome
  is reached, leaving budget unused.
- `DIAGNOSE` and `AUDIT` are report-only and never become implementation; high-impact findings get an
  independent false-positive check when budget permits.
