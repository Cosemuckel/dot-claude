# MCP configuration

This package uses MCP without Claude Code plugins. Servers are declared inline in the agents that need them, so none
enters the main orchestrator's tool surface.

## Enabled: Context7 (research-lead only)

`research-lead` declares `https://mcp.context7.com/mcp` and has `ToolSearch` for deferred discovery. Use it only for
current, version-specific library and framework documentation. Other leads do not get it (1.9.0), which keeps their
tool lists short; delegate library-doc questions to research. A host project's own `.mcp.json` is separate; review it
when strict MCP isolation matters.

## Enabled: Playwright (testing-lead and test-runner only)

Playwright is declared inline in `testing-lead` and `test-runner` and nowhere else; `evals/runtime_contracts.py` enforces
that. 1.9.0 had removed it to save context on every verification run; it was restored because UI verification needs it.
Needs Node.js 20+. The shipped frontmatter is:

1. Declared in both agents' frontmatter:

   ```yaml
   mcpServers:
     - playwright:
         type: stdio
         command: npx
         args: ["-y", "@playwright/mcp@1", "--headless", "--isolated", "--idle-timeout=300000"]
   ```

2. Do not also declare it in the project `.mcp.json`; the project file currently holds only gortex and roadmap.
3. Check with `/agents` and `/mcp` (a server may show only while its owning subagent is active).

The `@playwright/mcp@1` major line is pinned deliberately; upgrade it on purpose (the contract checks the pin). Browser interactions can mutate
remote state: use test fixtures and isolated environments. Without Playwright, `testing-lead` reports INCONCLUSIVE for
browser checks.

## Optional: Serena

Not enabled. If native navigation is insufficient, opt in at project scope with a reviewed, pinned release. The package
embeds no floating Git dependency; add it only when it beats native search/LSP for the project.

## Gortex (code-intelligence graph)

Project `.mcp.json` runs `gortex mcp` with `GORTEX_TOOLS=facade-v1`; the server talks to a shared daemon. The `roadmap` server is registered in the same file (see `mcp/README.md`).

1. Start the daemon: `gortex daemon start --detach`
2. Track the repo: `gortex track <repo-path>`
3. Check: `gortex daemon status`

Read-only facades (audit, planning, micro-reader, plan-worker): `explore`, `search`, `read`, `relations`, `trace`,
`capabilities`. `implementation-lead` and `implementation-worker`
also get `edit` and `refactor`. Gortex's builtin ignore excludes `.claude/`, so package files are not indexed; use
`Read`/`Grep` for them.
