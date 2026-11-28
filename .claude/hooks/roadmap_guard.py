#!/usr/bin/env python3
"""PreToolUse guard that confines the `roadmap-writer` agent to `<project>/ROADMAP.md`.

Acts only when `agent_type == "roadmap-writer"`; every other agent passes through untouched.

- Read/Write/Edit: `file_path` must be present and resolve (realpath, case-normalised) to exactly
  `<project>/ROADMAP.md`. `..` segments, symlink escapes, and every other file are rejected.
- Bash: the only allowed command is `py -3 <script> [--ready Mn] [ROADMAP.md]` where `<script>` resolves to exactly
  `<project>/.claude/tools/roadmap_check.py` and the optional file argument resolves to `<project>/ROADMAP.md`.
  Shell metacharacters, newlines, and `--project` or any abbreviation (`--p`, `--pr`, `--pro*`) are rejected.
- Any other tool is denied (fail closed): the writer's tool set is fixed.

Violations exit 2 (blocking). An internal failure exits 2 for roadmap-writer (fail closed) and 1 for any
other agent (non-blocking), so a bug here can never wedge the rest of the kit.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

WRITER_AGENT = "roadmap-writer"
ROADMAP_FILENAME = "ROADMAP.md"
CHECKER_RELATIVE = (".claude", "tools", "roadmap_check.py")
PATH_TOOLS = {"Read", "Write", "Edit"}

_TOKEN = r"[\w./\\:-]+"
_PLAIN_COMMAND = re.compile(rf"py -3 (?P<script>{_TOKEN})(?P<args>(?: {_TOKEN})*)")
_MILESTONE = re.compile(r"M[1-9]\d*")


def _project_dir(payload: dict[str, Any]) -> Path:
    candidate = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
    return Path(str(candidate))


def _resolved(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _same_file(left: Path, right: Path) -> bool:
    return os.path.normcase(str(_resolved(left))) == os.path.normcase(str(_resolved(right)))


def _base_dir(payload: dict[str, Any], project: Path) -> Path:
    return Path(str(payload.get("cwd") or project))


def _tool_input(payload: dict[str, Any]) -> dict[str, Any] | None:
    value = payload.get("tool_input")
    return value if isinstance(value, dict) else None


def _is_roadmap(raw: str, payload: dict[str, Any], project: Path) -> bool:
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = _base_dir(payload, project) / candidate
    return _same_file(candidate, project / ROADMAP_FILENAME)


def _check_path_tool(tool: str, payload: dict[str, Any], project: Path) -> str | None:
    tool_input = _tool_input(payload)
    if tool_input is None:
        return f"roadmap-writer {tool} input is missing."
    raw = tool_input.get("file_path")
    if not isinstance(raw, str) or not raw.strip():
        return f"roadmap-writer {tool} is missing file_path."
    if ".." in re.split(r"[\\/]", raw):
        return "roadmap-writer may not use `..` path segments."
    if not _is_roadmap(raw, payload, project):
        return f"roadmap-writer may only use {tool} on {ROADMAP_FILENAME} in the project root."
    return None


def _is_project_flag(arg: str) -> bool:
    """True for `--project`, `--project=...` or an abbreviation (`--p`, `--pr`, `--pro...`)."""
    name = arg.split("=", 1)[0]
    return name.startswith("--pro") or (len(name) >= 3 and "--project".startswith(name))


def _check_bash(payload: dict[str, Any], project: Path) -> str | None:
    tool_input = _tool_input(payload)
    command = tool_input.get("command") if tool_input else None
    if not isinstance(command, str) or not command.strip():
        return "roadmap-writer Bash command is missing."
    command = command.strip()
    if any(ch in command for ch in "\n\r\0"):
        return "roadmap-writer Bash command must be a single line."
    match = _PLAIN_COMMAND.fullmatch(command)
    if not match:
        return "roadmap-writer Bash is limited to `py -3 .claude/tools/roadmap_check.py [--ready Mn] [ROADMAP.md]` with no shell metacharacters."
    args = match.group("args").split()
    if any(_is_project_flag(arg) for arg in args):
        return "roadmap-writer must not pass --project or an abbreviation of it."
    rest = list(args)
    if rest[:1] == ["--ready"]:
        if len(rest) < 2 or not _MILESTONE.fullmatch(rest[1]):
            return "roadmap-writer `--ready` must be followed by a milestone id such as M3."
        rest = rest[2:]
    if len(rest) > 1 or (rest and (rest[0].startswith("-") or not _is_roadmap(rest[0], payload, project))):
        return "roadmap-writer may only pass `--ready Mn` and/or the project's ROADMAP.md."
    script = Path(match.group("script"))
    if not script.is_absolute():
        script = _base_dir(payload, project) / script
    if not _same_file(script, project.joinpath(*CHECKER_RELATIVE)):
        return "roadmap-writer may only run this project's .claude/tools/roadmap_check.py."
    return None


def evaluate_roadmap_call(payload: dict[str, Any], project: Path) -> tuple[bool, str]:
    """Return (allow, reason). Anything that is not a PreToolUse call by roadmap-writer always passes."""
    if payload.get("hook_event_name") != "PreToolUse" or payload.get("agent_type") != WRITER_AGENT:
        return True, ""
    tool = payload.get("tool_name")
    if tool in PATH_TOOLS:
        reason = _check_path_tool(tool, payload, project)
    elif tool == "Bash":
        reason = _check_bash(payload, project)
    else:
        reason = f"roadmap-writer may not use the {tool!r} tool."
    return (reason is None), (reason or "")


def main() -> int:
    agent = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 1
        agent = payload.get("agent_type")
        allow, reason = evaluate_roadmap_call(payload, _project_dir(payload))
        if not allow:
            print(f"roadmap guard: {reason}", file=sys.stderr)
            return 2
        return 0
    except Exception as exc:
        print(f"roadmap guard internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2 if agent == WRITER_AGENT else 1


if __name__ == "__main__":
    raise SystemExit(main())
