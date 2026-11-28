# MCP configuration

This package uses MCP without Claude Code plugins. Servers are declared inline in the agents that need them, so none
enters the main orchestrator's tool surface.

## Enabled: Context7 (research-lead only)

`research-lead` declares `https://mcp.context7.com/mcp` and has `ToolSearch` for deferred discovery. Use it only for
current, version-specific library and framework documentation. Other leads do not get it (1.9.0), which keeps their
tool lists short; delegate library-doc questions to research. A host project's own `.mcp.json` is separate; review it
when strict MCP isolation matters.

## Off by default: Playwright (UI/browser verification)

Playwright was removed from `testing-lead` and `test-runner` in 1.9.0 because its tool definitions cost context on
every verification run. For a UI task, enable it for that project:

1. Needs Node.js 20+. Add to the `testing-lead` (and optionally `test-runner`) frontmatter, plus `ToolSearch` in `tools`:

   ```yaml
   mcpServers:
     - playwright:
         type: stdio
         command: npx
         args: ["-y", "@playwright/mcp@1", "--headless", "--isolated", "--idle-timeout=300000"]
   ```

2. Alternatively declare the same server in the project `.mcp.json`.
3. Check with `/agents` and `/mcp` (a server may show only while its owning subagent is active).

The `@playwright/mcp@1` major line is pinned deliberately; upgrade it on purpose. Browser interactions can mutate
remote state: use test fixtures and isolated environments. Without Playwright, `testing-lead` reports INCONCLUSIVE for
browser checks.

## Optional: Serena

Not enabled. If native navigation is insufficient, opt in at project scope with a reviewed, pinned release. The package
embeds no floating Git dependency; add it only when it beats native search/LSP for the project.

## Gortex (code-intelligence graph)

Project `.mcp.json` runs `gortex mcp` with `GORTEX_TOOLS=facade-v1`; the server talks to a shared daemon.

1. Start the daemon: `gortex daemon start --detach`
2. Track the repo: `gortex track <repo-path>`
3. Check: `gortex daemon status`

Read-only facades (audit, planning, micro-reader, plan-worker): `explore`, `search`, `read`, `relations`, `trace`,
`capabilities`. `implementation-lead` and `implementation-worker`
also get `edit` and `refactor`. Gortex's builtin ignore excludes `.claude/`, so package files are not indexed; use
`Read`/`Grep` for them.
