#!/usr/bin/env python3
"""PreToolUse guard that confines the `vault-keeper` agent to the project vault.

Acts only when `agent_type == "vault-keeper"`; every other agent passes through untouched.

- Read/Grep/Glob/Write/Edit: every path (`file_path`, or `path` plus the Glob `pattern`) must be present and
  resolve inside `<project>/project-vault/` (no `..` segments, no symlink escape, never inside `.git`).
  Grep/Glob without an explicit `path` are denied because they would default to the whole project.
- Bash: the only allowed command is `py -3 <script> <subcommand> [plain args]` where `-m "<message>"` (double-quoted,
  allowlisted characters only, max 200) may appear anywhere among the args and `<script>` resolves to exactly `<project>/.claude/hooks/vault_ctl.py`.
  `suggest` accepts only `<note-id> [--task classify|summarize|title|all]`.
  Shell metacharacters, newlines, and `--project` or any abbreviation (`--p`, `--pr`, `--pro*`) are rejected.
- Any other tool is denied (fail closed): the keeper's tool set is fixed.

Violations exit 2 (blocking). An internal failure exits 2 for vault-keeper (fail closed) and 1 for any
other agent (non-blocking), so a bug here can never wedge the rest of the kit.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

VAULT_AGENT = "vault-keeper"
VAULT_DIRNAME = "project-vault"
CONTROLLER_RELATIVE = (".claude", "hooks", "vault_ctl.py")
WRITE_TOOLS = {"Write", "Edit"}
READ_TOOLS = {"Read", "Grep", "Glob"}
SUBCOMMANDS = {"status", "diff", "commit", "next-id", "new", "tracker", "open", "log", "queue", "log-event", "suggest",
               "wp-check", "wp-ready", "wp-set", "roadmap", "finish"}

_TOKEN = r"[\w./\\:,-]+"  # the comma only joins list values such as --write-scope a,b
_PLAIN_COMMAND = re.compile(rf"py -3 (?P<script>{_TOKEN})(?P<args>(?: {_TOKEN})*)")
# `-m "<message>"` may sit anywhere among the args. It is cut out first and must be double-quoted, 1-200 chars of
# an allowlist (ASCII letters, digits, space, and . , : ( ) / # + = @ _ - '), ending at a token boundary; what
# remains must then satisfy _PLAIN_COMMAND. Shell metacharacters (; & | < > % ^ " $ ` \) are never allowed.
_MESSAGE_ARG = re.compile(r" -m \"[A-Za-z0-9 .,:()/#+=@_'-]{1,200}\"(?= |$)")
_WILDCARDS = "*?[{"
_SUGGEST_ARGS = re.compile(r"[IT]-\d{4,6}(?:-[a-z0-9][a-z0-9-]{0,80})?(?: --task (?:classify|summarize|title|all))?")


def _project_dir(payload: dict[str, Any]) -> Path:
    candidate = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
    return Path(str(candidate))


def _resolved(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _base_dir(payload: dict[str, Any], project: Path) -> Path:
    return Path(str(payload.get("cwd") or project))


def _tool_input(payload: dict[str, Any]) -> dict[str, Any] | None:
    value = payload.get("tool_input")
    return value if isinstance(value, dict) else None


def _confine(raw: Any, field: str, tool: str, payload: dict[str, Any], project: Path) -> str | None:
    """Return a denial reason unless `raw` resolves to a location inside the vault and outside `.git`."""
    if not isinstance(raw, str) or not raw.strip():
        return f"vault-keeper {tool} is missing {field}."
    if ".." in re.split(r"[\\/]", raw):
        return "vault-keeper may not use `..` path segments."
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = _base_dir(payload, project) / candidate
    vault = _resolved(project / VAULT_DIRNAME)
    target = _resolved(candidate)
    try:
        relative = target.relative_to(vault)
    except ValueError:
        return f"vault-keeper may only use {tool} inside {VAULT_DIRNAME}/."
    if any(part.lower() == ".git" for part in relative.parts):
        return "vault-keeper may not touch git metadata."
    return None


def _check_path_tool(tool: str, payload: dict[str, Any], project: Path) -> str | None:
    tool_input = _tool_input(payload)
    if tool_input is None:
        return f"vault-keeper {tool} input is missing."
    field = "file_path" if tool in {"Write", "Edit", "Read"} else "path"
    reason = _confine(tool_input.get(field), field, tool, payload, project)
    if reason or tool != "Glob":
        return reason
    # A Glob pattern is itself a path: it must not climb out of, or be anchored outside, the search root.
    pattern = tool_input.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return "vault-keeper Glob is missing pattern."
    if ".." in re.split(r"[\\/]", pattern):
        return "vault-keeper may not use `..` path segments."
    if Path(pattern).is_absolute() or re.match(r"^[A-Za-z]:", pattern):
        literal = re.split(r"[*?\[{]", pattern, maxsplit=1)[0]
        return _confine(literal or pattern[:0], "pattern", tool, payload, project)
    if any(part.lower() == ".git" for part in re.split(r"[\\/]", pattern)):
        return "vault-keeper may not touch git metadata."
    return None


def _is_project_flag(arg: str) -> bool:
    """True for `--project`, `--project=...` or an abbreviation (`--p`, `--pr`, `--pro...`); `--priority` is fine."""
    name = arg.split("=", 1)[0]
    return name.startswith("--pro") or (len(name) >= 3 and "--project".startswith(name))


def _check_bash(payload: dict[str, Any], project: Path) -> str | None:
    tool_input = _tool_input(payload)
    command = tool_input.get("command") if tool_input else None
    if not isinstance(command, str) or not command.strip():
        return "vault-keeper Bash command is missing."
    command = command.strip()
    if any(ch in command for ch in "\n\r\0"):
        return "vault-keeper Bash command must be a single line."
    message = _MESSAGE_ARG.search(command)
    bare = command[:message.start()] + command[message.end():] if message else command
    match = _PLAIN_COMMAND.fullmatch(bare)
    if not match:
        return "vault-keeper Bash is limited to `py -3 .claude/hooks/vault_ctl.py <subcommand> [args] [-m \"message\"]` with no shell metacharacters."
    args = match.group("args").split()
    if any(arg.startswith("-m") and not arg.startswith("--") for arg in args):
        return "vault-keeper `-m` must be followed by a double-quoted message of allowed characters."
    if any(_is_project_flag(arg) for arg in args):
        return "vault-keeper must not pass --project or an abbreviation of it."
    if not args or args[0] not in SUBCOMMANDS:
        return "vault-keeper may only run: " + ", ".join(sorted(SUBCOMMANDS)) + "."
    if args[0] == "suggest" and (message or not _SUGGEST_ARGS.fullmatch(" ".join(args[1:]))):
        return "vault-keeper `suggest` takes only `<note-id> [--task classify|summarize|title|all]`."
    script = Path(match.group("script"))
    if not script.is_absolute():
        script = _base_dir(payload, project) / script
    expected = _resolved(project.joinpath(*CONTROLLER_RELATIVE))
    if os.path.normcase(str(_resolved(script))) != os.path.normcase(str(expected)):
        return "vault-keeper may only run this project's .claude/hooks/vault_ctl.py."
    return None


def evaluate_vault_call(payload: dict[str, Any], project: Path) -> tuple[bool, str]:
    """Return (allow, reason). Anything that is not a PreToolUse call by vault-keeper always passes."""
    if payload.get("hook_event_name") != "PreToolUse" or payload.get("agent_type") != VAULT_AGENT:
        return True, ""
    tool = payload.get("tool_name")
    if tool in WRITE_TOOLS | READ_TOOLS:
        reason = _check_path_tool(tool, payload, project)
    elif tool == "Bash":
        reason = _check_bash(payload, project)
    else:
        reason = f"vault-keeper may not use the {tool!r} tool."
    return (reason is None), (reason or "")


def main() -> int:
    agent = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 1
        agent = payload.get("agent_type")
        allow, reason = evaluate_vault_call(payload, _project_dir(payload))
        if not allow:
            print(f"vault guard: {reason}", file=sys.stderr)
            return 2
        return 0
    except Exception as exc:
        print(f"vault guard internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2 if agent == VAULT_AGENT else 1


if __name__ == "__main__":
    raise SystemExit(main())
