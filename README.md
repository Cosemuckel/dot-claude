# dot-claude

Claude Code behaviour set (CLAUDE.md, rules, agents, skills, playbooks, evals, hooks, docs, watchdog notes, settings, vendored MCPs). Kit version per `claude/VERSION`.

- `claude/` is the kit source. Make kit changes here.
- `.claude/` is this repo's own install of the kit (dogfood). It is written only by `claude/tools/kit_upgrade.py`; kit files must match `claude/`.

Installing the kit into other repos, MCP sync, and the commit rule: see [KIT-INSTALL.md](KIT-INSTALL.md).

Not included: user-level state (`~/.claude` memory, projects, sessions, history, caches, credentials) and local overrides (`settings.local.json`).
