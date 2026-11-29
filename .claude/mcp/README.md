# Vendored MCP servers

## roadmap_mcp

`roadmap_mcp/` is a vendored copy of the roadmap MCP: a stdlib-only Python stdio server (JSON-RPC 2.0) that stores
milestones, work packages (WPs), dependencies, and caveats in SQLite. It replaces the old root `ROADMAP.md` edits and
the `roadmap-writer` agent. Only `mcp/` and `docs/` are vendored; the store, bytecode, and any upstream `.git` are not.

- Server: `roadmap_mcp/mcp/server.py`, registered as server `roadmap` in the project-root `.mcp.json` (merged by `kit_upgrade`; `.claude/.mcp.json` is retired since 1.13.1).
- Tools: `mcp__roadmap__roadmap_poll`, `_query`, `_add`, `_plan`, `_status`, `_caveat`.
- Store: `roadmap.db` at the project root, set by `ROADMAP_MCP_DB` in the registration. It is gitignored together with
  its `-wal` and `-shm` files. Keep it on a local disk.
- Root `ROADMAP.md` is a generated view: `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py export-md -o ROADMAP.md`.
- Legacy import (empty store only): `py -3 .claude/mcp/roadmap_mcp/mcp/cli.py --db roadmap.db import <ROADMAP.md>`.
  The step-by-step procedure is the `roadmap-migration` skill.
- Design and details: `roadmap_mcp/mcp/README.md` and `roadmap_mcp/docs/`.
- Tests: `py -3 -m unittest discover -s .claude/mcp/roadmap_mcp/mcp/tests -v` (run from the repository root). Tests that need the live
  `ROADMAP.md` skip (not fail) when it is absent: the five modules import `repo_roadmap_md` from
  `tests/roadmap_support.py`, which is kept in `.claude/mcp/overlay/` and re-applied by `sync-roadmap-mcp.ps1`.

### Updating the vendored copy

Run from the repository root, pointing at an upstream roadmap_mcp checkout:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .claude/mcp/sync-roadmap-mcp.ps1 -Source <path-to-upstream-roadmap_mcp>
```

The script replaces `roadmap_mcp/mcp` and `roadmap_mcp/docs` wholesale, removes `.pyc`, `__pycache__`, and `.db` files
from the copy, and refuses a source that lacks `mcp/server.py`, `mcp/store.py`, `mcp/engine.py`, or `docs/`. Review the
diff afterwards and rerun the tests. There is no git submodule.
