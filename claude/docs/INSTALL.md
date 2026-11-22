# Installation

Package version: `1.6.0`

Install or upgrade with the bundled tool, run from the target project root (stdlib Python 3; `<kit>` is the package
directory, e.g. `claude/` in this repository):

```bash
py -3 <kit>/tools/kit_upgrade.py --check   # print the plan, change nothing
py -3 <kit>/tools/kit_upgrade.py --apply   # back up outside the project, apply, roll back on failure
```

Exit codes: 0 ok, 1 error (rolled back), 2 conflicts. Files you modified are kept and a patch is written to
`.claude/upgrade-conflicts/`; `settings.json` is merged by key; files the kit does not ship and `project-vault/` are not
touched. Start a NEW Claude Code session afterwards (a running session keeps the old configuration). See
[`UPGRADE-1.6.0.md`](UPGRADE-1.6.0.md). The package does not require a project `.mcp.json`; its bundled MCP definitions
are inline in the owning agent files.

The project settings select `orchestrator` as the default agent. Start normally:

```bash
claude
```

The explicit equivalent is:

```bash
claude --agent orchestrator
```

The first run may prompt for project trust or MCP authorization. Review those prompts before proceeding.

Install the validator dependency before running the static check:

```bash
python -m pip install -r .claude/evals/requirements.txt
```

Check configuration with separate commands:

```text
/agents
/mcp
```

`/agents` should show the project agents. `/mcp` should show the MCP connections when their owning agents are
active/connected.

For Playwright MCP, Node.js 20+ is required. The package uses the `@playwright/mcp@1` major line with headless and
isolated browser profiles. Treat the dependency as an explicit release input and upgrade it deliberately after
compatibility verification.

## Model allocation

- The only allowed model IDs are `claude-sonnet-5-5` and `claude-haiku-5-5`.
- The project main session is pinned to `claude-sonnet-5-5`; every agent and semantic watchdog uses one of those two IDs.
- The main orchestrator exposes only approved `Agent(...)` dispatch. It has no file, search, shell, web, MCP, edit,
  write, or test tools. All repository work is performed by agents.
- If a pinned model ID is unavailable, report the blocker; do not fall back to an alias or another model.
- Use the prescribed launch command so the main model remains explicit: `claude --model claude-sonnet-5-5 --agent orchestrator`.

## Serena

See [`docs/MCP.md`](MCP.md). It is optional and not enabled by this package.

## Safety note

The package intentionally does not grant broad permissions or bypass permission checks. Your repository and
organization settings remain authoritative.

## Watchdog

The package enables a project-scoped orchestration watchdog through `.claude/settings.json`.

No extra process is required. The watchdog is silent when behavior is valid and intervenes only on clear
process violations. The watchdog has a deterministic command hook for hard Agent graph/budget enforcement, Haiku
prompt hooks for semantic proportionality (Agent and Bash calls) and subagent completion review, and a deterministic
Stop hook (`hooks/stop_guard.py`, no model call). The Stop hook is a fail-open heuristic: it blocks only a final message
that claims completion while also reporting an unresolved `FAIL`/`INCONCLUSIVE` status, allows stopping while the
message says work is still waiting on background agents, and blocks at most once (it allows when `stop_hook_active` is
true).

The hooks in `.claude/settings.json` use the Windows launcher `py -3` in exec form (`"command": "py"`,
`"args": ["-3", ...]`). This requires Python 3 with `py.exe` installed and a Claude Code version that supports
exec-form `args`. Portability: `py` is Windows-only. On macOS/Linux, change the three hook entries (Agent guard,
Stop guard, SessionEnd) to `python3` or `python`. The deterministic guard hook (`PreToolUse` on `Agent`) sets
`"onFailure": "block"`, which requires Claude Code 2.1.295 or later. If `py` or Python is missing, or the script fails,
Agent calls are blocked rather than silently running without the budget guard. The `Stop` and `SessionEnd` hooks do
not set `onFailure` and never block on failure.

The semantic layer is model-based and intentionally conservative. The graph/budget gate is deterministic and should
be treated as the hard runtime boundary.

The package also supports report-only `AUDIT` and `DIAGNOSE` intents via `audit-lead`; these do not modify the
target or automatically enter implementation.

## Project vault

Since 1.5.0 the `SessionStart` and `UserPromptSubmit` hooks run `hooks/vault_ctl.py`, which creates and maintains the
Obsidian-compatible `project-vault/` folder (a git worktree of branch `obsidian`; see [`VAULT.md`](VAULT.md)). It needs
Python 3 and, preferably, git; without git it falls back to a plain folder. Set `CLAUDE_VAULT_DISABLE=1` to turn it off.
The three new hook entries (`SessionStart`, `UserPromptSubmit`, and the `vault_guard.py` `PreToolUse` entry) use the same
`py -3` launcher as the others, so change them to `python3` or `python` on macOS/Linux as well.

## Control-plane verification

Run the package checks after changing orchestration, permissions, hooks, or evaluation files:

```bash
python .claude/evals/structural_check.py
python .claude/evals/runtime_contracts.py
python .claude/evals/kit_upgrade_check.py
```

The first check validates static package structure.

The second runs deterministic control-plane contract scenarios for permissions, routing, watchdog
configuration, budget arithmetic, MCP scope, documentation consistency, and release hygiene. The third tests `tools/kit_upgrade.py` in temporary directories.

The deterministic Agent guard can be regression-tested offline, but these checks do not replace live Claude Code trace
testing in the target environment.

The validator is additive: extra project agents/skills/rules/playbooks and an existing `.mcp.json` are not errors. They
are not automatically added to the hardened orchestration graph, however. To make a new agent routable from the kit's
main session, update the deterministic graph in `.claude/hooks/agent_guard.py` and its regression checks deliberately.
