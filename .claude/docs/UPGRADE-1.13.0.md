# Upgrade 1.13.0: roadmap MCP store

## What changed

- The plan record is the roadmap MCP store: `.claude/mcp/roadmap_mcp` (stdlib only), registered as server `roadmap` in
  `.mcp.json`, with tools `mcp__roadmap__roadmap_poll`, `_query`, `_add`, `_plan`, `_status`, `_caveat`. The store file is
  `roadmap.db` at the project root (gitignored). The root `ROADMAP.md` is a generated view:
  `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py export-md -o ROADMAP.md`.
- `planning-lead` is the only roadmap writer (`roadmap_add`, `roadmap_plan`, `roadmap_status`, `roadmap_caveat`; reads
  `roadmap_poll`, `roadmap_query`). The orchestrator has no roadmap tools and dispatches `planning-lead` for each roadmap
  operation.
- Retired (deleted by the upgrade when unmodified): `agents/roadmap-writer.md`, `hooks/roadmap_guard.py`,
  `tools/roadmap_check.py`, `evals/milestone_check.py`, `skills/milestone-planning/`, `skills/roadmap-protocol/`,
  `docs/ROADMAP.md`.
- Settings: the roadmap guard hook and the `Bash(py -3 *roadmap_check.py *)` permission are removed; `mcp__roadmap__*` is
  allowed.
- Added: `skills/roadmap-migration/SKILL.md` (moves an old-format `ROADMAP.md` into an empty store) and
  `mcp/sync-roadmap-mcp.ps1` (re-vendors the server from an upstream checkout).

## Upgrade steps

1. Run `py -3 <kit>/tools/kit_upgrade.py --check`, then `--apply`. Modified retired files are kept and reported as
   conflicts with patches in `.claude/upgrade-conflicts/`; resolve them by hand.
2. If the project has an old-format `ROADMAP.md` you still need as a plan, migrate it with `skills/roadmap-migration`
   (empty store only). Otherwise keep it as a historical document.
3. Confirm `.mcp.json` registers the `roadmap` server and that `ROADMAP_MCP_DB` points at a local disk.
4. Vendored tests: `py -3 -m unittest discover -s .claude/mcp/roadmap_mcp/mcp/tests -v`. Tests that need the live
   `ROADMAP.md` skip when it is absent.
