# Task sizing and delegation budgets

Before the first agent call, give each request one intent (`CHANGE`, `DIAGNOSE`, `AUDIT`, `QUESTION`) and one class;
class sets the budget of descendant agent calls per user prompt.

| Class | Typical work | Budget | Research | Planning | Fan-out |
|---|---|---:|---|---|---|
| TRIVIAL | narrow fact, tiny deterministic edit | 4 | forbidden | forbidden | one path |
| SMALL | bounded local or multi-file change | 6 | forbidden; one `micro-reader` for a named blocking fact | forbidden | one path at a time |
| MODERATE | cross-cutting, real ambiguity | 12 | when material | when it changes direction | independent work only |
| COMPLEX | large, risky, multi-system | 24 | bounded | bounded | independent work only |

Every descendant call counts; direct tool use inside a lead does not. Roadmap bookkeeping uses the roadmap MCP tools
(`mcp__roadmap__*`) from inside `planning-lead` only. The orchestrator has no roadmap tools, so each roadmap operation is
an Agent(planning-lead) dispatch that counts against the budget like any other descendant call.

Big requests become Milestones in the roadmap MCP store (`planning-lead` rules, `milestone-run` playbook);
TRIVIAL/SMALL skip the roadmap.

## Control block

Every `Agent` handoff starts with:

```text
ORCHESTRATION CONTROL
class: TRIVIAL | SMALL | MODERATE | COMPLEX
budget_before: <integer>
budget_after: <integer>
purpose: <one sentence>
research: forbidden | exception-only | allowed
```

`budget_after` = `budget_before` - 1. The deterministic runtime guard counts accepted calls per Claude Code
`prompt_id` and is the source of truth; siblings in parallel Agent calls may share a `budget_before`. Never raise,
reset, or omit the class or budget; on exhaustion, stop spawning.

## Proportionality

- TRIVIAL and SMALL: no `research-lead` or `planning-lead` (the guard rejects them); TRIVIAL also no playbook or
  parallel workers. MODERATE/COMPLEX: each extra agent must add isolation, independent work, or fresh verification.
- Research is opt-in, not a ritual: name the uncertainty it resolves and the decision that depends on it.
  Skip planning when the path is obvious.
- Parallel Agent calls only for independent work with no shared writes; same-file edits stay in one context.
- A failure or retry grants no new budget; fix the concrete failure. Stop once the outcome is reached.
- `DIAGNOSE` and `AUDIT` never become implementation.
