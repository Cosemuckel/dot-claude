#!/usr/bin/env python3
"""PreToolUse guard that confines the `vault-keeper` agent to the project vault.

Acts only when `agent_type == "vault-keeper"`; every other agent passes through untouched.

- Write/Edit: the resolved file must live inside `<project>/project-vault/` (no `..` segments, no
  symlink escape, never inside a `.git` path).
- Bash: the only allowed command is `py -3 <...>/hooks/vault_ctl.py <subcommand and plain args>`,
  optionally ending in `-m "<message>"`. Shell metacharacters outside the quoted message are rejected.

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

_TOKEN = r"[\w./\\:-]+"
_PLAIN_COMMAND = re.compile(rf"^py -3 (?P<script>{_TOKEN}vault_ctl\.py)(?P<args>(?: {_TOKEN})*)$")
_MESSAGE_COMMAND = re.compile(
    rf"^py -3 (?P<script>{_TOKEN}vault_ctl\.py)(?P<args>(?: {_TOKEN})*) -m "
    r"(?:\"[^\"`$\\\n\r]*\"|'[^'\n\r]*')$"
)


def _project_dir(payload: dict[str, Any]) -> Path:
    candidate = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
    return Path(str(candidate))


def _resolved(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _check_write(payload: dict[str, Any], project: Path) -> str | None:
    tool_input = payload.get("tool_input")
    raw = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return "vault-keeper write is missing file_path."
    if ".." in re.split(r"[\\/]", raw):
        return "vault-keeper may not use `..` path segments."
    base = Path(str(payload.get("cwd") or project))
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = base / candidate
    vault = _resolved(project / VAULT_DIRNAME)
    target = _resolved(candidate)
    try:
        relative = target.relative_to(vault)
    except ValueError:
        return f"vault-keeper may only write inside {VAULT_DIRNAME}/."
    if ".git" in relative.parts:
        return "vault-keeper may not write inside git metadata."
    return None


def _check_bash(payload: dict[str, Any], project: Path) -> str | None:
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return "vault-keeper Bash command is missing."
    command = command.strip()
    match = _MESSAGE_COMMAND.match(command) or _PLAIN_COMMAND.match(command)
    if not match:
        return "vault-keeper Bash is limited to `py -3 <path>/hooks/vault_ctl.py <subcommand> [args] [-m \"message\"]` with no shell metacharacters."
    if "--project" in match.group("args").split():
        return "vault-keeper must not override --project."
    script = Path(match.group("script"))
    if not script.is_absolute():
        script = Path(str(payload.get("cwd") or project)) / script
    script = _resolved(script)
    vault = _resolved(project / VAULT_DIRNAME)
    if script.parent.name != "hooks":
        return "vault_ctl.py must be invoked from the kit's hooks/ directory."
    try:
        script.relative_to(vault)
    except ValueError:
        return None
    return "vault_ctl.py must not be run from inside the vault."


def evaluate_vault_call(payload: dict[str, Any], project: Path) -> tuple[bool, str]:
    """Return (allow, reason). Non-vault-keeper agents and unrelated tools always pass."""
    if payload.get("hook_event_name") != "PreToolUse" or payload.get("agent_type") != VAULT_AGENT:
        return True, ""
    tool = payload.get("tool_name")
    if tool in {"Write", "Edit"}:
        reason = _check_write(payload, project)
    elif tool == "Bash":
        reason = _check_bash(payload, project)
    else:
        return True, ""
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
