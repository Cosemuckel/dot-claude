# Upgrade to 1.13.1

Fixes the roadmap MCP registration. Claude Code reads only the project-root `.mcp.json`. Version 1.13.0 wrote the
`roadmap` entry to `.claude/.mcp.json`, which Claude Code ignores, so the roadmap tools never appeared in a project
without a root `.mcp.json`. The entry also used `${CLAUDE_PROJECT_DIR}` in `args`, which Claude Code does not expand
on spawn, so the server exited at once.

1. From the project root, run `py -3 <kit>/tools/kit_upgrade.py --check`, then `--apply` (see [`INSTALL.md`](INSTALL.md)).
2. The upgrader creates the project-root `.mcp.json`, or merges the canonical entry into it, keeping every other
   server (for example `gortex`):
   `"roadmap": {"command": "py", "args": ["-3", ".claude/mcp/roadmap_mcp/mcp/server.py"], "env": {"ROADMAP_MCP_DB": "roadmap.db"}}`.
3. A `roadmap` entry you customized is never overwritten. It is reported as a conflict (exit 2), and the canonical form
   is written to `.claude/upgrade-conflicts/.mcp.json.patch`. Merge it by hand. The exact 1.13.0 `roadmap` entry (with `${CLAUDE_PROJECT_DIR}`) is not a customization: it is replaced silently with the canonical entry.
4. `.claude/.mcp.json` is retired: deleted when unmodified, kept and reported when modified.
5. Start a new Claude Code session. Approve the project server `roadmap` when Claude Code asks; `/mcp` should list it.

Portability: `py -3` is the Windows launcher. On macOS or Linux, change `command` to `python3` and drop `-3` in the
root `.mcp.json` entry. Expect a conflict on later upgrades until you do, because the entry then differs from the
canonical form.
