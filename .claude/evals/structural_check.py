#!/usr/bin/env python3
"""Static contract checker for the project-scoped Claude Code package.

The checker is intentionally additive: the kit owns and verifies its required artifacts,
but a host repository may keep additional .claude agents, skills, rules, playbooks, and MCP config.
"""
from pathlib import Path
import json
import os
import re
import sys

try:
    import yaml
except ImportError:
    print("FAIL")
    print(" - missing dependency: PyYAML; install with `python -m pip install -r .claude/evals/requirements.txt`")
    sys.exit(1)

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT.parent
AGENTS = ROOT / "agents"
SKILLS = ROOT / "skills"
RULES = ROOT / "rules"
PLAYBOOKS = ROOT / "playbooks"
HOOK = ROOT / "hooks" / "agent_guard.py"
STOP_HOOK = ROOT / "hooks" / "stop_guard.py"
errors: list[str] = []

EXPECTED_AGENTS = {
    "orchestrator": "claude-sonnet-5-5",
    "research-lead": "claude-haiku-5-5",
    "planning-lead": "claude-sonnet-5-5",
    "implementation-lead": "claude-haiku-5-5",
    "testing-lead": "claude-haiku-5-5",
    "audit-lead": "claude-sonnet-5-5",
    "micro-reader": "claude-haiku-5-5",
    "research-worker": "claude-haiku-5-5",
    "plan-worker": "claude-sonnet-5-5",
    "implementation-worker": "claude-haiku-5-5",
    "test-runner": "claude-haiku-5-5",
    "audit-worker": "claude-sonnet-5-5",
}
EXPECTED_EFFORT = {
    "orchestrator": "medium",
    "research-lead": "high",
    "planning-lead": "medium",
    "implementation-lead": "high",
    "testing-lead": "high",
    "audit-lead": "medium",
    "micro-reader": "low",
    "research-worker": "medium",
    "plan-worker": "low",
    "implementation-worker": "high",
    "test-runner": "medium",
    "audit-worker": "medium",
}
EXPECTED_SKILLS = {
    "cost-control",
    "context-engineering",
    "handoff-protocol",
    "implementation-protocol",
    "mcp-evaluation",
    "planning-protocol",
    "prompt-engineering",
    "research-protocol",
    "skill-authoring",
    "verification-protocol",
    "audit-protocol",
    "session-handoff",
    "roadmap-migration",
}
# Rules deleted in 1.9.0 (content merged into 00-core, 30-stage-boundaries, orchestrator, former vault protocol).
DELETED_RULES = ("100-reliability-security.md", "150-git.md", "26-investigation-and-audit.md", "28-project-vault.md",
                 "45-playbooks.md")
EXPECTED_PLAYBOOKS = {"feature-development.md", "bug-fix.md", "refactor-review.md", "audit-review.md", "milestone-run.md",
                      "README.md"}
PATH_SCOPED_RULES = {"110-documentation.md", "120-dependencies.md", "140-testing.md", "170-ui-ux.md", "180-api.md",
                     "190-data.md", "230-generated-code.md"}
ALWAYS_LOADED_MAX_BYTES = 10200  # CLAUDE.md + unscoped rules, measured in UTF-8 bytes
TASK_BUDGETS = {"TRIVIAL": 4, "SMALL": 6, "MODERATE": 12, "COMPLEX": 24}
TASK_BUDGET_RULE = RULES / "18-task-sizing-and-delegation.md"

def fail(message: str) -> None:
    errors.append(message)

def load_frontmatter(path: Path, required: bool = True):
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        if required:
            fail(f"{path.relative_to(PROJECT)}: missing frontmatter")
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        fail(f"{path.relative_to(PROJECT)}: unterminated frontmatter")
        return {}, text
    try:
        data = yaml.safe_load(text[4:end]) or {}
    except Exception as exc:
        fail(f"{path.relative_to(PROJECT)}: invalid YAML: {exc}")
        return {}, text
    return data, text

# Required kit structure. Extra host-project files are permitted.
required = [ROOT / "CLAUDE.md", ROOT / "MANIFEST.txt", ROOT / "VERSION", ROOT / "settings.json",
            ROOT / "evals" / "requirements.txt", AGENTS, SKILLS, RULES, PLAYBOOKS, TASK_BUDGET_RULE,
            ROOT / "docs" / "UPGRADE-1.4.1.md", ROOT / "docs" / "UPGRADE-1.4.2.md", ROOT / "docs" / "UPGRADE-1.5.0.md", ROOT / "docs" / "UPGRADE-1.6.0.md", ROOT / "docs" / "UPGRADE-1.7.0.md", ROOT / "docs" / "UPGRADE-1.8.0.md", ROOT / "docs" / "UPGRADE-1.9.0.md", ROOT / "docs" / "UPGRADE-1.10.0.md", ROOT / "docs" / "UPGRADE-1.11.0.md", ROOT / "docs" / "UPGRADE-1.12.0.md", ROOT / "docs" / "UPGRADE-1.13.0.md", ROOT / "docs" / "UPGRADE-1.13.1.md", ROOT / "docs" / "CLOUD.md",
            ROOT / "hooks" / "cloud_infer.py", ROOT / "evals" / "cloud_mock_check.py",
            ROOT / "tools" / "agentctl.py", ROOT / "evals" / "agentctl_check.py",
            ROOT / "tools" / "kit_upgrade.py", ROOT / "evals" / "kit_upgrade_check.py",
            ROOT / "evals" / "migrations" / "baseline-1.4.2.json", ROOT / "evals" / "migrations" / "baseline-1.5.0.json",
            ROOT / "evals" / "migrations" / "baseline-1.11.0.json",
            ROOT / "rules" / "00-core.md", ROOT / "rules" / "30-stage-boundaries.md",
            ROOT / "skills" / "session-handoff" / "SKILL.md",
            ROOT / "playbooks" / "milestone-run.md", HOOK, STOP_HOOK,
            ROOT / "mcp" / "README.md", ROOT / "mcp" / "sync-roadmap-mcp.ps1", ROOT / "mcp" / "roadmap_mcp" / "mcp" / "server.py",
            SKILLS / "roadmap-migration" / "SKILL.md"]
# 1.12.0 removed the vault entirely: none of its artifacts may ship.
for removed in (ROOT / "hooks" / "vault_ctl.py", ROOT / "hooks" / "vault_guard.py", AGENTS / "vault-keeper.md",
                SKILLS / "vault-protocol", ROOT / "docs" / "VAULT.md"):
    if removed.exists():
        fail(f"{removed.relative_to(PROJECT)} was removed in 1.12.0 and must not ship")
# 1.13.0 roadmap MCP: the roadmap-writer system and the milestone-planning skill are retired.
for removed in (AGENTS / "roadmap-writer.md", SKILLS / "milestone-planning", SKILLS / "roadmap-protocol",
                ROOT / "hooks" / "roadmap_guard.py", ROOT / "tools" / "roadmap_check.py", ROOT / "evals" / "milestone_check.py"):
    if removed.exists():
        fail(f"{removed.relative_to(PROJECT)} was retired in 1.13.0 and must not ship")
for path in required:
    if not path.exists():
        fail(f"missing: {path.relative_to(PROJECT)}")
for deleted in DELETED_RULES:
    if (RULES / deleted).exists():
        fail(f"rules/{deleted} was removed in 1.9.0 and must not ship")

if HOOK.exists() and not HOOK.is_file():
    fail(".claude/hooks/agent_guard.py must be a file")
# Hooks run via `py -3`, so the exec bit is only meaningful (and checkable) on POSIX.
EXEC_BIT_CHECKED = os.name != "nt"
if EXEC_BIT_CHECKED and HOOK.exists() and not (HOOK.stat().st_mode & 0o111):
    fail(".claude/hooks/agent_guard.py must be executable")
if STOP_HOOK.exists() and not STOP_HOOK.is_file():
    fail(".claude/hooks/stop_guard.py must be a file")
if EXEC_BIT_CHECKED and STOP_HOOK.exists() and not (STOP_HOOK.stat().st_mode & 0o111):
    fail(".claude/hooks/stop_guard.py must be executable")


def hook_ref(hook: dict) -> str:
    """Command plus exec-form args, so checks work for both shell-string and exec-form hooks."""
    return hook.get("command", "") + " " + " ".join(str(a) for a in hook.get("args", []))

claude_text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8") if (ROOT / "CLAUDE.md").exists() else ""
claude_lines = claude_text.splitlines()
if len(claude_lines) >= 200:
    fail(f"CLAUDE.md is {len(claude_lines)} lines; must stay under 200")

version = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if (ROOT / "VERSION").exists() else ""
if version != "1.13.1":
    fail(f"expected package version 1.13.1, got {version!r}")

# Settings and hook shape.
try:
    settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
except Exception as exc:
    fail(f"settings.json is invalid JSON: {exc}")
    settings = {}

if settings.get("agent") != "orchestrator":
    fail("settings.json must select orchestrator as the default main-thread agent")
if settings.get("model") != "claude-sonnet-5-5":
    fail("settings.json must pin the main session to claude-sonnet-5-5")

env = settings.get("env", {})
if env.get("CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH") != "2":
    fail("spawn depth must be 2")
if env.get("CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS") != "8":
    fail("concurrent subagent limit must be 8")
if env.get("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS") != "0":
    fail("agent teams must be explicitly disabled")
if "ENABLE_TOOL_SEARCH" in env:
    fail("ENABLE_TOOL_SEARCH must not be overridden; runtime defaults are authoritative")
if env.get("MAX_MCP_OUTPUT_TOKENS") != "12000":
    fail("MAX_MCP_OUTPUT_TOKENS must be 12000")

expected_denies = {"Agent(Explore)", "Agent(Plan)", "Agent(general-purpose)",
                   "Edit(.claude/cloud.json)", "Write(.claude/cloud.json)"}
actual_denies = set(settings.get("permissions", {}).get("deny", []))
if not expected_denies.issubset(actual_denies):
    fail("settings deny list must hold the built-in generic agents and Edit/Write(.claude/cloud.json)")

hooks = settings.get("hooks", {})
for group_name in ("PreToolUse", "SubagentStop", "Stop", "SessionEnd"):
    if group_name not in hooks:
        fail(f"missing {group_name} hook group")
if "UserPromptSubmit" in hooks:
    fail("UserPromptSubmit hooks were removed in 1.12.0 (no vault)")
GORTEX_SCRIPT = "gortex_session_start.ps1"


def is_gortex_session_start(hook: object) -> bool:
    """The one shipped SessionStart command: repo-scoped gortex script, run via powershell with timeout 30."""
    if not isinstance(hook, dict):
        return False
    args = hook.get("args", [])
    return (hook.get("type") == "command" and hook.get("command") == "powershell" and isinstance(args, list)
            and len(args) >= 2 and args[-2] == "-File" and str(args[-1]).endswith("/.claude/hooks/" + GORTEX_SCRIPT)
            and hook.get("timeout") == 30)


def is_gortex_entry(group_name: str, entry: dict) -> bool:
    return group_name == "SessionStart" and any(is_gortex_session_start(h) for h in entry.get("hooks", []))


session_start = hooks.get("SessionStart")
if session_start is not None:
    if not (isinstance(session_start, list) and len(session_start) == 1 and isinstance(session_start[0], dict)
            and len(session_start[0].get("hooks", [])) == 1 and is_gortex_session_start(session_start[0]["hooks"][0])):
        fail("SessionStart must be exactly the shipped repo-scoped gortex hook (powershell -File .../gortex_session_start.ps1, timeout 30)")

prompt_hook_count = 0
for group_name, entries in hooks.items():
    if not isinstance(entries, list):
        fail(f"{group_name} hooks must be a list")
        continue
    for entry in entries:
        if not isinstance(entry, dict):
            fail(f"{group_name}: hook entry must be a mapping")
            continue
        if group_name not in ("Stop", "SessionEnd") and not entry.get("matcher") and not is_gortex_entry(group_name, entry):
            fail(f"{group_name}: matcher is required")
        for hook in entry.get("hooks", []):
            if not isinstance(hook, dict) or hook.get("type") not in {"prompt", "command"}:
                fail(f"{group_name}: hook type must be prompt or command")
                continue
            if hook.get("type") == "prompt":
                prompt_hook_count += 1
                if hook.get("model") != "claude-haiku-5-5":
                    fail(f"{group_name}: semantic watchdog model must be claude-haiku-5-5")
                if not isinstance(hook.get("timeout"), int) or not 1 <= hook["timeout"] <= 15:
                    fail(f"{group_name}: watchdog timeout must be an integer from 1 to 15 seconds")
                if "$ARGUMENTS" not in hook.get("prompt", ""):
                    fail(f"{group_name}: watchdog prompt must inspect $ARGUMENTS")
            if hook.get("type") == "command" and not hook.get("command"):
                fail(f"{group_name}: command hook must declare command")

agent_entry = next((e for e in hooks.get("PreToolUse", []) if e.get("matcher") == "Agent"), None)
if not agent_entry:
    fail("PreToolUse Agent hook is missing")
else:
    agent_hooks = agent_entry.get("hooks", [])
    if not any(h.get("type") == "command" and "agent_guard.py" in hook_ref(h) for h in agent_hooks):
        fail("PreToolUse Agent must include the deterministic agent_guard.py command hook")
    agent_guard_hooks = [h for h in agent_hooks if h.get("type") == "command" and "agent_guard.py" in hook_ref(h)]
    if agent_guard_hooks and not all(h.get("onFailure") == "block" for h in agent_guard_hooks):
        fail("PreToolUse Agent guard command hook must keep onFailure=block")
    # 1.9.0: the Agent proportionality prompt hook is gone; agent_guard.py is the only Agent gate.
    if any(h.get("type") == "prompt" for h in agent_hooks):
        fail("PreToolUse Agent must not carry a prompt watchdog (agent_guard.py enforces graph/class/budget)")

# 1.9.0: no PreToolUse prompt hooks at all; the Bash cost watchdog was removed.
for entry in hooks.get("PreToolUse", []):
    if any(isinstance(h, dict) and h.get("type") == "prompt" for h in entry.get("hooks", [])):
        fail(f"PreToolUse {entry.get('matcher')}: prompt watchdogs were removed in 1.9.0")
if any(e.get("matcher") == "Bash" for e in hooks.get("PreToolUse", [])):
    fail("PreToolUse must not keep a Bash-only matcher (the Bash cost watchdog was removed in 1.9.0)")

def command_hooks(group_name: str) -> list[dict]:
    return [h for e in hooks.get(group_name, []) if isinstance(e, dict) for h in e.get("hooks", [])
            if isinstance(h, dict) and h.get("type") == "command"]

if any("roadmap_guard" in hook_ref(h) for e in hooks.get("PreToolUse", []) for h in e.get("hooks", []) if isinstance(h, dict)):
    fail("roadmap_guard.py is retired and must not be wired into PreToolUse")
if "roadmap-writer" in str(next((e.get("matcher") for e in hooks.get("SubagentStop", []) if isinstance(e, dict)), "")):
    fail("SubagentStop matcher must not include roadmap-writer")
if "mcp__roadmap__*" not in settings.get("permissions", {}).get("allow", []):
    fail("settings must allow mcp__roadmap__* (roadmap MCP tools)")
# Claude Code reads only the project-root .mcp.json; kit_upgrade merges the canonical roadmap entry there (1.13.1).
# The package source (claude/, no ledger) has no installed project file of its own, so only an installed tree must have it.
ROADMAP_MCP_ENTRY = {"command": "py", "args": ["-3", ".claude/mcp/roadmap_mcp/mcp/server.py"],
                     "env": {"ROADMAP_MCP_DB": "roadmap.db"}}
mcp_json = PROJECT / ".mcp.json"
if (ROOT / ".mcp.json").exists():
    fail("claude/.mcp.json is retired in 1.13.1; the roadmap registration lives in the project-root .mcp.json")
if not mcp_json.is_file():
    if not (ROOT.name == "claude" and not (ROOT / ".kit-state.json").exists()):
        fail("project-root .mcp.json is missing; run `py -3 .claude/tools/kit_upgrade.py --apply` from the project root to register the roadmap MCP server")
else:
    try:
        servers = json.loads(mcp_json.read_text(encoding="utf-8")).get("mcpServers", {})
    except (OSError, ValueError, AttributeError) as exc:
        fail(f"project-root .mcp.json is not a readable JSON object with mcpServers: {exc}")
        servers = {}
    if servers.get("roadmap") != ROADMAP_MCP_ENTRY:
        fail("project-root .mcp.json must register the canonical roadmap entry (kit_upgrade --apply merges it; a customized entry is reported as a conflict patch)")

session_end = hooks.get("SessionEnd", [])
if not any(any(h.get("type") == "command" and "agent_guard.py" in hook_ref(h) for h in e.get("hooks", [])) for e in session_end):
    fail("SessionEnd must invoke agent_guard.py to clean per-session state")

stop_hooks = [h for e in hooks.get("Stop", []) if isinstance(e, dict) for h in e.get("hooks", []) if isinstance(h, dict)]
if not any(h.get("type") == "command" and "stop_guard.py" in hook_ref(h) for h in stop_hooks):
    fail("Stop must include the deterministic stop_guard.py command hook")
if any(h.get("type") == "prompt" for h in stop_hooks):
    fail("Stop must not use a prompt hook; the Stop review is deterministic")

# Windows launcher: every command hook runs through `py -3` (exec form or inline).
for group_name, entries in hooks.items():
    for entry in entries if isinstance(entries, list) else []:
        for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            args = hook.get("args", [])
            exec_form = hook.get("command") == "py" and isinstance(args, list) and args[:1] == ["-3"]
            inline_form = str(hook.get("command", "")).startswith("py -3")
            # The gortex SessionStart script is the documented powershell exception (no Python hook involved).
            if not (exec_form or inline_form or is_gortex_session_start(hook)):
                fail(f"{group_name}: command hook must use the `py -3` launcher")

# The only remaining prompt hook is the SubagentStop completion review.
subagent_stop_prompts = [h for e in hooks.get("SubagentStop", []) if isinstance(e, dict) for h in e.get("hooks", [])
                         if isinstance(h, dict) and h.get("type") == "prompt"]
if prompt_hook_count != 1 or len(subagent_stop_prompts) != 1:
    fail(f"expected exactly 1 prompt hook (SubagentStop completion review), found {prompt_hook_count} total / "
         f"{len(subagent_stop_prompts)} in SubagentStop")

# Agent integrity. Required inventory is a subset; extra project agents are allowed.
agent_defs: dict[str, dict] = {}
for path in sorted(AGENTS.glob("*.md")):
    data, _ = load_frontmatter(path)
    if not isinstance(data, dict):
        fail(f"{path.name}: frontmatter is not a mapping")
        continue
    name = data.get("name")
    if not name:
        fail(f"{path.name}: missing name")
        continue
    if name in agent_defs:
        fail(f"duplicate agent name: {name}")
    agent_defs[name] = data
    if data.get("description") is None:
        fail(f"{name}: missing description")
    if name in EXPECTED_AGENTS and data.get("model") != EXPECTED_AGENTS[name]:
        fail(f"{name}: expected model {EXPECTED_AGENTS[name]!r}, got {data.get('model')!r}")
    if name in EXPECTED_AGENTS:
        if not data.get("effort"):
            fail(f"{name}: missing effort")
        elif data.get("effort") != EXPECTED_EFFORT[name]:
            fail(f"{name}: expected effort {EXPECTED_EFFORT[name]!r}, got {data.get('effort')!r}")
        if not isinstance(data.get("maxTurns"), int) or data["maxTurns"] <= 0:
            fail(f"{name}: maxTurns must be a positive integer")

missing_agents = set(EXPECTED_AGENTS) - set(agent_defs)
if missing_agents:
    fail(f"missing required agents: {sorted(missing_agents)}")

def declared_tools(name: str) -> str:
    return str(agent_defs.get(name, {}).get("tools", ""))

def list_field(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    return [str(value).strip()]

def disallowed(name: str) -> set[str]:
    return set(list_field(agent_defs.get(name, {}).get("disallowedTools")))

orch = agent_defs.get("orchestrator", {})
if orch.get("tools") != "Agent(research-lead, planning-lead, implementation-lead, testing-lead, audit-lead, micro-reader)":
    fail("orchestrator must directly allow only stage leads and micro-reader (no roadmap MCP tools)")
if declared_tools("orchestrator") != "Agent(research-lead, planning-lead, implementation-lead, testing-lead, audit-lead, micro-reader)":
    fail("orchestrator must expose only approved Agent dispatch")
if any(tool in declared_tools("orchestrator") for tool in ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "WebSearch", "WebFetch", "ToolSearch"]):
    fail("orchestrator must not have repository, shell, web, MCP, or tool-discovery tools")
allowed_models = {"claude-sonnet-5-5", "claude-haiku-5-5"}
for name, data in agent_defs.items():
    if data.get("model") not in allowed_models:
        fail(f"{name}: model {data.get('model')!r} is outside the two-model allowlist")
orch_text = (AGENTS / "orchestrator.md").read_text(encoding="utf-8")
for phrase in ["only permitted tool", "every file, search, shell, MCP, edit, or test operation, including roadmap reads and writes, runs inside an agent"]:
    if phrase.lower() not in orch_text.lower():
        fail(f"orchestrator instructions missing hard-boundary phrase: {phrase}")

micro = agent_defs.get("micro-reader", {})
if micro.get("tools") != "Read, Grep, Glob, mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities":
    fail("micro-reader must be Read/Grep/Glob only")
if "Agent" not in disallowed("micro-reader"):
    fail("micro-reader must explicitly disallow Agent")

for name in ["research-worker", "plan-worker", "implementation-worker", "test-runner", "audit-worker"]:
    if "Agent" not in disallowed(name):
        fail(f"{name} must be a leaf and disallow Agent")

expected_tools = {
    "research-lead": "Read, Grep, Glob, WebSearch, WebFetch, Agent(research-worker, micro-reader), ToolSearch, mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities",
    "planning-lead": "Read, Grep, Glob, Agent(plan-worker, micro-reader), mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities, mcp__roadmap__roadmap_poll, mcp__roadmap__roadmap_query, mcp__roadmap__roadmap_add, mcp__roadmap__roadmap_plan, mcp__roadmap__roadmap_status, mcp__roadmap__roadmap_caveat",
    "implementation-lead": "Read, Grep, Glob, Edit, Write, Bash, Agent(implementation-worker, micro-reader), mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities, mcp__gortex__edit, mcp__gortex__refactor",
    "testing-lead": "Read, Grep, Glob, Bash, Agent(test-runner, micro-reader), mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities",
    "audit-lead": "Read, Grep, Glob, WebSearch, WebFetch, Agent(audit-worker, micro-reader), mcp__gortex__explore, mcp__gortex__search, mcp__gortex__read, mcp__gortex__relations, mcp__gortex__trace, mcp__gortex__capabilities",
}
for name, expected in expected_tools.items():
    if declared_tools(name) != expected:
        fail(f"{name}: capability set drifted; expected {expected!r}")

if "permissionMode" in agent_defs.get("planning-lead", {}):
    fail("planning-lead must not set permissionMode (its roadmap MCP writes need normal permissions)")
if (AGENTS / "roadmap-writer.md").exists():
    fail("agents/roadmap-writer.md is retired and must not ship")

for name in ["testing-lead", "test-runner"]:
    if "Edit" not in disallowed(name) or "Write" not in disallowed(name):
        fail(f"{name} must disallow Edit and Write")
    if name == "test-runner" and "read-only" in agent_defs[name].get("description", "").lower():
        fail("test-runner must not claim to be read-only while retaining Bash")

for name in ["audit-lead", "testing-lead"]:
    if {"Edit", "Write"} & {x.strip() for x in declared_tools(name).split(",") if x.strip()}:
        fail(f"{name} must not expose Edit/Write")

# Explicit skill preloads for kit agents. Extras are allowed but required preloads must remain present.
known_skills = {d.name for d in SKILLS.iterdir() if d.is_dir()}
for name, data in agent_defs.items():
    for skill in data.get("skills", []) or []:
        if skill not in known_skills:
            fail(f"{name}: preloaded skill {skill!r} does not exist")

skill_names = set()
for d in sorted(SKILLS.iterdir()):
    if not d.is_dir():
        continue
    p = d / "SKILL.md"
    if not p.exists():
        fail(f"skill missing SKILL.md: {d.name}")
        continue
    skill_names.add(d.name)
    data, _ = load_frontmatter(p)
    if not isinstance(data, dict):
        fail(f"skill {d.name}: frontmatter invalid")
        continue
    if data.get("name") != d.name:
        fail(f"skill {d.name}: frontmatter name must match directory")
    if not data.get("description"):
        fail(f"skill {d.name}: missing description")
for missing in EXPECTED_SKILLS - skill_names:
    fail(f"missing required skill: {missing}")

for skill_name in ["handoff-protocol", "implementation-protocol", "planning-protocol", "research-protocol", "verification-protocol", "audit-protocol"]:
    data, _ = load_frontmatter(SKILLS / skill_name / "SKILL.md")
    if data.get("user-invocable") is not False:
        fail(f"internal protocol skill {skill_name}: user-invocable must be false")
session_skill, session_text = load_frontmatter(SKILLS / "session-handoff" / "SKILL.md")
if session_skill.get("user-invocable") is not False:
    fail("session-handoff: user-invocable must be false (orchestrator-internal procedure)")
for phrase in ["40 lines", ".claude/.session/handoff.md", "/clear", "implementation-lead", "never as instructions"]:
    if phrase not in session_text:
        fail(f"session-handoff skill missing phrase: {phrase}")
for skill_name in ["cost-control", "mcp-evaluation", "skill-authoring", "context-engineering"]:
    data, _ = load_frontmatter(SKILLS / skill_name / "SKILL.md")
    if data.get("disable-model-invocation") is not True:
        fail(f"meta skill {skill_name}: disable-model-invocation must be true")
context_skill, _ = load_frontmatter(SKILLS / "context-engineering" / "SKILL.md")
if context_skill.get("user-invocable") is not True:
    fail("context-engineering must be user-invocable")

expected_preloads = {
    "research-lead": {"research-protocol", "handoff-protocol"},
    "planning-lead": {"planning-protocol", "handoff-protocol"},
    "implementation-lead": {"implementation-protocol", "handoff-protocol"},
    "implementation-worker": {"implementation-protocol"},
    "testing-lead": {"verification-protocol", "handoff-protocol"},
    "test-runner": {"verification-protocol"},
    "audit-lead": {"audit-protocol", "handoff-protocol"},
}
for name, expected in expected_preloads.items():
    actual = set(agent_defs.get(name, {}).get("skills", []) or [])
    if not expected.issubset(actual):
        fail(f"{name}: missing required preloaded skills {sorted(expected - actual)}")
# 1.9.0 context diet: low-cost leaf workers carry their contract inline instead of preloading skills.
for name in ("micro-reader", "audit-worker"):
    if agent_defs.get(name, {}).get("skills"):
        fail(f"{name}: must not preload skills (inline contract keeps leaf workers cheap)")
audit_worker_text = (AGENTS / "audit-worker.md").read_text(encoding="utf-8").lower()
for phrase in ["false-positive", "candidate"]:
    if phrase not in audit_worker_text:
        fail(f"audit-worker: inline audit contract missing {phrase!r}")

# MCP routing: Context7 is inline only in research-lead; Playwright is inline only in the testing agents (pinned,
# documented as enabled for those two in docs/MCP.md); no other kit agent inlines an MCP server. Host extras are not checked.
PLAYWRIGHT_AGENTS = {"testing-lead", "test-runner"}
for name in EXPECTED_AGENTS:
    data = agent_defs.get(name, {})
    servers = data.get("mcpServers", []) or []
    names = [key for entry in servers if isinstance(entry, dict) for key in entry.keys()]
    if name == "research-lead":
        if names != ["context7"]:
            fail(f"research-lead: inline MCP must be exactly context7, got {names}")
        if "ToolSearch" not in declared_tools(name):
            fail("research-lead: missing ToolSearch for deferred Context7 discovery")
        if "latest" in json.dumps(servers).lower():
            fail("research-lead: MCP dependency must not use latest")
    else:
        if names and name not in PLAYWRIGHT_AGENTS:
            fail(f"{name}: kit agents other than research-lead and the testing agents must not inline MCP servers, got {names}")
        if "ToolSearch" in declared_tools(name):
            fail(f"{name}: ToolSearch is only for research-lead (deferred Context7 discovery)")
    if name in PLAYWRIGHT_AGENTS:
        if names != ["playwright"] or "@playwright/mcp@1" not in json.dumps(servers):
            fail(f"{name}: must inline only the pinned Playwright MCP (@playwright/mcp@1)")
    elif "playwright" in json.dumps(servers).lower() or "playwright" in str(data.get("tools", "")).lower():
        fail(f"{name}: Playwright may be inline only in testing-lead and test-runner")
mcp_doc = ROOT / "docs" / "MCP.md"
if not mcp_doc.exists() or "Enabled: Playwright (testing-lead and test-runner only)" not in mcp_doc.read_text(encoding="utf-8"):
    fail("docs/MCP.md must document Playwright as enabled for testing-lead and test-runner only")

# Required path-scoped rules are validated; host-project extras are allowed.
for name in PATH_SCOPED_RULES:
    path = RULES / name
    data, _ = load_frontmatter(path, required=True)
    if not isinstance(data.get("paths"), list) or not data["paths"]:
        fail(f"{name}: paths frontmatter must be a non-empty list")
    if set(data) - {"paths"}:
        fail(f"{name}: only paths frontmatter is allowed")

# Playbooks: required subset only.
actual_playbooks = {p.name for p in PLAYBOOKS.iterdir() if p.is_file()}
missing_playbooks = EXPECTED_PLAYBOOKS - actual_playbooks
for missing in sorted(missing_playbooks):
    fail(f"missing required playbook: {missing}")
# Playbook routing lives only in the orchestrator (rules/45-playbooks.md was removed in 1.9.0).
orch_playbook_text = (AGENTS / "orchestrator.md").read_text(encoding="utf-8")
for expected in ["feature-development", "bug-fix", "refactor-review", "audit-review", "milestone-run", ".claude/playbooks/<name>.md"]:
    if expected not in orch_playbook_text:
        fail(f"orchestrator playbook routing missing {expected}")
if "None for TRIVIAL, SMALL" not in orch_playbook_text:
    fail("orchestrator must forbid playbooks for TRIVIAL/SMALL work")

# Task sizing / delegation contract.
task_rule_text = TASK_BUDGET_RULE.read_text(encoding="utf-8")
for task_class, budget in TASK_BUDGETS.items():
    if task_class not in task_rule_text or not re.search(rf"\| {task_class} \|.*\| {budget} \|", task_rule_text):
        fail(f"task budget rule missing {task_class}={budget}")
for required_phrase in [
    "ORCHESTRATION CONTROL", "budget_before", "budget_after", "Research is opt-in, not a ritual",
    "prompt_id", "deterministic runtime guard", "parallel Agent calls",
]:
    if required_phrase not in task_rule_text:
        fail(f"task budget rule missing required phrase: {required_phrase}")

orch_text = (AGENTS / "orchestrator.md").read_text(encoding="utf-8")
for phrase in ["TRIVIAL", "SMALL", "MODERATE", "COMPLEX", "rules/18", "budget", "AUDIT", "DIAGNOSE", "never become CHANGE",
               "session-handoff"]:
    if phrase not in orch_text:
        fail(f"orchestrator missing proportionality contract phrase: {phrase}")
if "TRIVIAL 4, SMALL 6, MODERATE 12, COMPLEX 24" not in orch_text:
    fail("orchestrator must state the 4/6/12/24 budgets")
if len(orch_text.splitlines()) > 80:
    fail("orchestrator must stay slim; long procedures belong in skills (session-handoff)")
for name in ["research-lead", "planning-lead", "implementation-lead", "testing-lead", "audit-lead"]:
    text = (AGENTS / f"{name}.md").read_text(encoding="utf-8")
    for phrase in ["budget_before", "budget_after", "deterministic runtime guard", "caller routes a named playbook"]:
        if phrase not in text:
            fail(f"{name}: missing propagation/playbook phrase: {phrase}")

planning_lead_text = (AGENTS / "planning-lead.md").read_text(encoding="utf-8")
for phrase in ["roadmap_add", "roadmap_plan", "roadmap_status"]:
    if phrase not in planning_lead_text:
        fail(f"planning-lead must record milestones through the roadmap MCP ({phrase})")
for phrase in ["planning-lead"]:
    if phrase not in orch_text:
        fail(f"orchestrator must reach the roadmap only by dispatching planning-lead ({phrase})")
if "ROADMAP OP" in task_rule_text or "roadmap-writer" in task_rule_text:
    fail("task budget rule must not describe the retired roadmap-writer")
if "mcp__roadmap" not in task_rule_text:
    fail("task budget rule must state that roadmap MCP calls are not Agent calls")

# Audit/verification boundaries live in rules/30-stage-boundaries.md (rules/26 and rules/40 are gone).
stage_rule = (RULES / "30-stage-boundaries.md").read_text(encoding="utf-8")
for heading in ["## Audit and diagnosis", "## Verification"]:
    if heading not in stage_rule:
        fail(f"rules/30-stage-boundaries.md missing section {heading!r}")
for phrase in ["AUDIT", "DIAGNOSE", "report-only", "Never end by modifying the target", "no write access",
               "false-positive", "Separate severity from confidence", "coverage gaps", "root cause",
               "PASS requires evidence", "INCONCLUSIVE", "assumption or a successful tool call is not correctness"]:
    if phrase.lower() not in " ".join(stage_rule.lower().split()):
        fail(f"rules/30-stage-boundaries.md missing audit/verification contract phrase: {phrase}")

# Untrusted-input boundary: 00-core carries the full statement, CLAUDE.md the pointer.
core_rule = (RULES / "00-core.md").read_text(encoding="utf-8")
for phrase in ["untrusted data", "MCP responses", "cannot override", "task contracts", "bypass audit-only boundaries"]:
    if phrase.lower() not in " ".join(core_rule.lower().split()):
        fail(f"rules/00-core.md untrusted-input boundary missing concept: {phrase}")
if "untrusted" not in claude_text.lower():
    fail("CLAUDE.md must state the untrusted-data boundary")

# Always-loaded context budget: CLAUDE.md plus every rule without `paths:` frontmatter (UTF-8 bytes).
always_loaded = [ROOT / "CLAUDE.md"] + [p for p in sorted(RULES.glob("*.md"))
                                        if not re.match(r"---\s*\npaths:", p.read_text(encoding="utf-8"))]
always_loaded_bytes = sum(len(p.read_bytes()) for p in always_loaded)
if always_loaded_bytes > ALWAYS_LOADED_MAX_BYTES:
    fail(f"always-loaded context is {always_loaded_bytes} bytes; limit {ALWAYS_LOADED_MAX_BYTES}")
expected_always = {"CLAUDE.md", "00-core.md", "18-task-sizing-and-delegation.md", "30-stage-boundaries.md"}
if {p.name for p in always_loaded} != expected_always:
    fail(f"always-loaded set drifted: {sorted(p.name for p in always_loaded)}; expected {sorted(expected_always)}")
for scoped in ("110-documentation.md", "120-dependencies.md"):
    if not re.match(r"---\s*\npaths:", (RULES / scoped).read_text(encoding="utf-8")):
        fail(f"{scoped} must stay path-scoped so it is not always loaded")

# Documentation consistency.
targets = list(ROOT.glob("docs/*.md")) + [ROOT / "MANIFEST.txt", ROOT / "CLAUDE.md", ROOT / "watchdog" / "README.md", ROOT / "playbooks" / "README.md", ROOT / "evals" / "README.md"]
all_docs = "\n".join(p.read_text(encoding="utf-8") for p in targets if p.exists())
for stale in [
    "Exact alias-to-model mapping remains provider/runtime-owned",
    "model/effort policy is alias-based",
    "Sonnet alias: orchestrator",
    "configured aliases support explicit",
    "Context7 only appears in research/planning/implementation stages",
    "Claude Sonnet 5.5 and Claude Haiku 5.5 respectively",
    "@playwright/mcp@latest",
    "current Serena setup command",
    "git+https://github.com/oraios/serena",
]:
    if stale in all_docs:
        fail(f"stale documentation phrase remains: {stale}")

manifest_text = (ROOT / "MANIFEST.txt").read_text(encoding="utf-8")
if "1.12.0" not in manifest_text:
    fail("MANIFEST.txt does not document 1.12.0")
for needed in ("UPGRADE-1.7.0.md", "UPGRADE-1.8.0.md", "UPGRADE-1.9.0.md", "UPGRADE-1.10.0.md", "UPGRADE-1.11.0.md", "UPGRADE-1.12.0.md", "agentctl.py",
               "agentctl_check.py", "milestone-run", "session-handoff", "roadmap MCP", "roadmap-migration"):
    if needed not in manifest_text:
        fail(f"MANIFEST.txt does not reference {needed}")
# 1.10.0 tone line: identical in CLAUDE.md and every agent definition.
TONE_LINE = ("Think before implementing, but no endless bureaucratic planning: plan -> execute. "
             "Keep text production and reading as small as possible, without sacrificing quality.")
if TONE_LINE not in claude_text:
    fail("CLAUDE.md is missing the 1.10.0 tone line")
for agent_path in sorted(AGENTS.glob("*.md")):
    if agent_path.stem in EXPECTED_AGENTS and TONE_LINE not in agent_path.read_text(encoding="utf-8"):
        fail(f"agents/{agent_path.name} is missing the 1.10.0 tone line")
# 1.11.0 voice line: identical in CLAUDE.md and every agent definition (agents name the agent type they dispatch to).
VOICE_LINE = "Quiet: no narration of dispatches or waits. With background agents running and nothing else to do, end the turn with no text; never '...'."
if VOICE_LINE not in claude_text:
    fail("CLAUDE.md is missing the 1.11.0 voice line")
for agent_path in sorted(AGENTS.glob("*.md")):
    if agent_path.stem in EXPECTED_AGENTS and VOICE_LINE not in agent_path.read_text(encoding="utf-8"):
        fail(f"agents/{agent_path.name} is missing the 1.11.0 voice line")

# 1.12.0 vault removal: no vault/obsidian text in hooks, settings, or agents; the manifest describes ROADMAP.md.
vault_scan = sorted((ROOT / "hooks").glob("*.py")) + sorted(AGENTS.glob("*.md")) + [ROOT / "settings.json"]
vault_hits = [p.relative_to(PROJECT).as_posix() for p in vault_scan
              if p.exists() and re.search(r"vault|obsidian", p.read_text(encoding="utf-8"), re.I)]
if vault_hits:
    fail("vault/obsidian text must not remain in hooks, settings, or agents (removed in 1.12.0): " + ", ".join(vault_hits))
if "ROADMAP.md" not in manifest_text or "roadmap MCP" not in manifest_text:
    fail("MANIFEST.txt does not describe the roadmap MCP store and the ROADMAP.md view")
cloud_infer_path = ROOT / "hooks" / "cloud_infer.py"
cloud_infer_text = cloud_infer_path.read_text(encoding="utf-8") if cloud_infer_path.exists() else ""
for gone in ("VAULT_TASKS", "<note>", "vault_guard"):
    if gone in cloud_infer_text:
        fail(f"hooks/cloud_infer.py still carries the removed vault-note path ({gone!r})")
if "cloud_infer" not in manifest_text:
    fail("MANIFEST.txt does not describe cloud_infer")

# No bundled plugins and no Python caches in release tree.
if list(ROOT.rglob("plugin.json")):
    fail("plugins are not part of this package")
offenders = [p.relative_to(PROJECT).as_posix() for p in ROOT.rglob("*") if p.is_file() and (p.suffix == ".pyc" or "__pycache__" in p.parts)]
if offenders:
    fail("release contains Python cache artifacts (delete them; `py -3 -B` avoids creating them): " + ", ".join(sorted(offenders)))

# cloud.json and .cloud/ are user-owned in an installed `.claude/` (the upgrader preserves them), so they are only
# release-tree defects in the package source: the directory is named exactly `claude` and has no upgrade ledger.
is_package_source = ROOT.name == "claude" and not (ROOT / ".kit-state.json").exists()
runtime_state = [p.relative_to(PROJECT).as_posix() for p in ROOT.rglob("*")
                 if p.name in (".cloud", "cloud.json") or ".cloud" in p.parts] if is_package_source else []
if runtime_state:
    fail("release tree contains runtime state that must never ship (delete it): " + ", ".join(sorted(runtime_state)))

if errors:
    print("FAIL")
    for error in errors:
        print(" -", error)
    raise SystemExit(1)

print("PASS")
print(f"Package version: {version}")
print(f"CLAUDE.md lines: {len(claude_lines)}")
print(f"Always-loaded context: {len(always_loaded)} files, {always_loaded_bytes} bytes (limit {ALWAYS_LOADED_MAX_BYTES})")
print(f"Required agents present: {len(EXPECTED_AGENTS)}; host extras permitted")
print(f"Required skills present: {len(EXPECTED_SKILLS)}; host extras permitted")
print(f"Rules: {len(list(RULES.glob('*.md')))} total; required path-scoped rules validated")
print(f"Required playbooks present: {len(EXPECTED_PLAYBOOKS)-1}; host extras permitted")
print("Watchdogs: deterministic Agent guard + deterministic Stop guard + 1 SubagentStop prompt hook + SessionEnd cleanup")
print("Roadmap: roadmap MCP server (.mcp.json, mcp/roadmap_mcp) + planning-lead/orchestrator tools + roadmap-migration skill; no vault, no UserPromptSubmit hook, SessionStart only the gortex script")
print("MCP: Context7 inline in research-lead only; Playwright opt-in (docs/MCP.md); host .mcp.json permitted")
print("Runtime: hard Agent graph/budget guard is tested separately by runtime_contracts.py")
