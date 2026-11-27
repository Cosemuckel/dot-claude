#!/usr/bin/env python3
"""Deterministic control-plane checks for the Claude orchestration package.

This suite validates the package declarations and directly exercises the deterministic
Agent guard with representative allowed/blocked calls. It does not claim to be a live
Claude Code integration test; live trace verification remains environment-dependent.
"""
from __future__ import annotations

import contextlib
import http.server
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

try:
    import yaml
except ImportError:
    print("FAIL")
    print(" - missing dependency: PyYAML; install with `python -m pip install -r .claude/evals/requirements.txt`")
    raise SystemExit(1)

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT.parent
AGENTS = ROOT / "agents"
RULES = ROOT / "rules"
errors: list[str] = []
inconclusive: list[str] = []

def load_frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        errors.append(f"{path.relative_to(PROJECT)}: missing frontmatter")
        return {}
    end = text.find("\n---\n", 4)
    if end < 0:
        errors.append(f"{path.relative_to(PROJECT)}: unterminated frontmatter")
        return {}
    try:
        data = yaml.safe_load(text[4:end]) or {}
    except Exception as exc:
        errors.append(f"{path.relative_to(PROJECT)}: invalid YAML: {exc}")
        return {}
    return data if isinstance(data, dict) else {}

def agent(name: str) -> dict:
    return load_frontmatter(AGENTS / f"{name}.md")

def tools_for(name: str) -> set[str]:
    raw = str(agent(name).get("tools", ""))
    return {part.strip() for part in raw.split(",") if part.strip()}

def disallowed_for(name: str) -> set[str]:
    value = agent(name).get("disallowedTools", []) or []
    if isinstance(value, list):
        return {str(x).strip() for x in value if str(x).strip()}
    if isinstance(value, str):
        return {x.strip() for x in value.split(",") if x.strip()}
    return {str(value).strip()}

def load_hook(name: str):
    path = ROOT / "hooks" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def load_guard():
    return load_hook("agent_guard")

def hook_ref(hook: dict) -> str:
    return hook.get("command", "") + " " + " ".join(str(a) for a in hook.get("args", []))

def control(task_class: str, before: int, purpose: str = "bounded verification") -> str:
    after = before - 1
    return ("ORCHESTRATION CONTROL\n"
            f"class: {task_class}\n"
            f"budget_before: {before}\n"
            f"budget_after: {after}\n"
            f"purpose: {purpose}\n"
            "research: forbidden")

def payload(parent: str, child: str | None = None, task_class: str = "MODERATE", before: int = 12) -> dict:
    tool_input = {}
    if child is not None:
        tool_input["subagent_type"] = child
        tool_input["prompt"] = control(task_class, before)
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "session_id": "runtime-test",
        "prompt_id": "prompt-runtime-test",
        "agent_type": parent,
        "tool_input": tool_input,
    }

def check_declared_graph() -> None:
    expected = {
        "orchestrator": {"research-lead", "planning-lead", "implementation-lead", "testing-lead", "audit-lead", "micro-reader", "vault-keeper"},
        "research-lead": {"research-worker", "micro-reader"},
        "planning-lead": {"plan-worker", "micro-reader"},
        "implementation-lead": {"implementation-worker", "micro-reader"},
        "testing-lead": {"test-runner", "micro-reader"},
        "audit-lead": {"audit-worker", "micro-reader"},
    }
    for owner, want in expected.items():
        raw = str(agent(owner).get("tools", ""))
        actual = set()
        for match in re.findall(r"Agent\(([^)]+)\)", raw):
            actual.update(x.strip() for x in match.split(","))
        if actual != want:
            errors.append(f"{owner}: declared graph drifted; expected {sorted(want)}, got {sorted(actual)}")

def check_capability_boundaries() -> None:
    settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
    if settings.get("model") != "claude-sonnet-5-5":
        errors.append("main session model is not pinned to claude-sonnet-5-5")
    allowed = {"claude-sonnet-5-5", "claude-haiku-5-5"}
    for path in sorted(AGENTS.glob("*.md")):
        data = load_frontmatter(path)
        if data.get("model") not in allowed:
            errors.append(f"{data.get('name', path.stem)} uses an unapproved model: {data.get('model')!r}")
    if str(agent("orchestrator").get("tools", "")) != "Agent(research-lead, planning-lead, implementation-lead, testing-lead, audit-lead, micro-reader, vault-keeper)":
        errors.append("orchestrator is not restricted to approved Agent dispatch only")
    orch_text = (AGENTS / "orchestrator.md").read_text(encoding="utf-8").lower()
    if "only permitted tool" not in orch_text or "runs inside an agent" not in orch_text:
        errors.append("orchestrator agent-only boundary is not explicit")
    if tools_for("micro-reader") != {"Read", "Grep", "Glob"}:
        errors.append("micro-reader capability drifted")
    for name in ["research-worker", "plan-worker", "implementation-worker", "test-runner", "audit-worker", "micro-reader"]:
        if "Agent" not in disallowed_for(name):
            errors.append(f"{name} must disallow Agent")
    if "Bash" in tools_for("audit-worker") or {"Edit", "Write"} & tools_for("audit-worker"):
        errors.append("audit-worker must remain capability-level read-only")
    for name in ["testing-lead", "test-runner"]:
        if not {"Edit", "Write"}.issubset(disallowed_for(name)):
            errors.append(f"{name} must disallow Edit and Write")

def check_watchdogs(settings: dict) -> None:
    hooks = settings.get("hooks", {})
    prompt_groups = []
    for group, entries in hooks.items():
        for entry in entries:
            for hook in entry.get("hooks", []):
                if hook.get("type") == "prompt":
                    prompt_groups.append(group)
                    if hook.get("model") != "claude-haiku-5-5":
                        errors.append(f"{group} prompt watchdog model drifted from claude-haiku-5-5")
                    if "$ARGUMENTS" not in hook.get("prompt", ""):
                        errors.append(f"{group} prompt watchdog does not inspect $ARGUMENTS")
    # 1.9.0: the Bash cost-watchdog and Agent proportionality prompt hooks were removed (the latter is now
    # enforced deterministically by agent_guard.py); only the SubagentStop completion review remains.
    if prompt_groups != ["SubagentStop"]:
        errors.append(f"expected exactly one prompt hook (SubagentStop), got {prompt_groups}")
    for group in ("PreToolUse",):
        for entry in hooks.get(group, []):
            if entry.get("matcher") == "Bash":
                errors.append("removed Bash cost-watchdog matcher is back in PreToolUse")
            if entry.get("matcher") == "Agent" and any(h.get("type") == "prompt" for h in entry.get("hooks", [])):
                errors.append("Agent PreToolUse must not carry a prompt hook (proportionality is deterministic)")
    all_command_refs = " ".join(
        hook_ref(h) for entries in hooks.values() for e in entries for h in e.get("hooks", []) if h.get("type") == "command"
    )
    for script in ("agent_guard.py", "vault_ctl.py", "vault_guard.py", "stop_guard.py"):
        if script not in all_command_refs:
            errors.append(f"deterministic hook {script} is not wired in settings.json")
    agent_entry = next((e for e in hooks.get("PreToolUse", []) if e.get("matcher") == "Agent"), None)
    if not agent_entry or not any(h.get("type") == "command" and "agent_guard.py" in hook_ref(h) for h in agent_entry.get("hooks", [])):
        errors.append("Agent PreToolUse hook lacks deterministic guard")
    session_end = hooks.get("SessionEnd", [])
    if not any(any(h.get("type") == "command" and "agent_guard.py" in hook_ref(h) for h in e.get("hooks", [])) for e in session_end):
        errors.append("SessionEnd cleanup hook is missing")
    stop_hooks = [h for e in hooks.get("Stop", []) for h in e.get("hooks", [])]
    if not any(h.get("type") == "command" and "stop_guard.py" in hook_ref(h) for h in stop_hooks):
        errors.append("Stop group lacks the deterministic stop_guard.py command hook")
    if any(h.get("type") == "prompt" for h in stop_hooks):
        errors.append("Stop group must not contain a prompt hook")


def check_stop_guard() -> None:
    stop = load_hook("stop_guard")

    def stop_payload(message, active=False, event="Stop") -> dict:
        data = {"hook_event_name": event, "stop_hook_active": active}
        if message is not None:
            data["last_assistant_message"] = message
        return data

    allow, _ = stop.evaluate_stop(stop_payload("Still waiting on research-lead running in the background. The fix is complete. Status: FAIL"))
    if not allow:
        errors.append("stop guard blocked a message that is waiting on background work")
    allow, _ = stop.evaluate_stop(stop_payload("The fix is complete. Status: FAIL", active=True))
    if not allow:
        errors.append("stop guard blocked despite stop_hook_active (must be one-shot)")
    allow, _ = stop.evaluate_stop(stop_payload("All checks passed. PASS"))
    if not allow:
        errors.append("stop guard blocked a verified completion message")
    allow, reason = stop.evaluate_stop(stop_payload("The fix is complete. Status: FAIL"))
    if allow or not reason:
        errors.append("stop guard failed to block a completion claim with unresolved FAIL")
    for message in ("", "   ", None):
        allow, _ = stop.evaluate_stop(stop_payload(message))
        if not allow:
            errors.append(f"stop guard blocked an empty or missing message ({message!r})")

    script = ROOT / "hooks" / "stop_guard.py"
    blocking = json.dumps(stop_payload("The fix is complete. Status: FAIL"))
    proc = subprocess.run([sys.executable, str(script)], input=blocking, capture_output=True, text=True, timeout=20)
    try:
        decision = json.loads(proc.stdout)
    except ValueError:
        decision = {}
    if proc.returncode != 0 or decision.get("decision") != "block" or not decision.get("reason"):
        errors.append("stop_guard.py did not emit a block decision with exit 0 for a contradictory message")
    other = json.dumps(stop_payload("The fix is complete. Status: FAIL", event="SubagentStop"))
    proc = subprocess.run([sys.executable, str(script)], input=other, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0 or proc.stdout.strip():
        errors.append("stop_guard.py acted on a non-Stop event")
    proc = subprocess.run([sys.executable, str(script)], input="not json {{{", capture_output=True, text=True, timeout=20)
    if proc.returncode != 0 or proc.stdout.strip():
        errors.append("stop_guard.py must fail open (exit 0, no block) on garbage stdin")


def check_runtime_guard() -> None:
    guard = load_guard()
    # Valid parent -> child.
    ok, _, state = guard.evaluate_agent_call(payload("orchestrator", "research-lead"), None)
    if not ok or state.get("consumed") != 1:
        errors.append("guard rejected a valid orchestrator -> research-lead call")
    # Same prompt, same task class: another sibling consumes another unit.
    ok, _, state = guard.evaluate_agent_call(payload("orchestrator", "planning-lead", before=11), state)
    if not ok or state.get("consumed") != 2:
        errors.append("guard failed to account for a second valid accepted Agent call")
    # TRIVIAL/SMALL hard-block research-lead and planning-lead; MODERATE/COMPLEX still allow them.
    for cls, total in (("TRIVIAL", 4), ("SMALL", 6)):
        for stage in ("research-lead", "planning-lead"):
            ok, reason, _ = guard.evaluate_agent_call(payload("orchestrator", stage, cls, total), None)
            if ok or stage not in reason:
                errors.append(f"guard failed to block {cls} -> {stage} (got ok={ok}, reason={reason!r})")
        ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "implementation-lead", cls, total), None)
        if not ok:
            errors.append(f"guard rejected {cls} -> implementation-lead")
        ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", cls, total), None)
        if not ok:
            errors.append(f"guard rejected {cls} -> micro-reader")
    for cls, total in (("MODERATE", 12), ("COMPLEX", 24)):
        for stage in ("research-lead", "planning-lead"):
            ok, reason, _ = guard.evaluate_agent_call(payload("orchestrator", stage, cls, total), None)
            if not ok:
                errors.append(f"guard rejected {cls} -> {stage}: {reason}")
    # Lead cannot spawn sibling stage.
    ok, reason, _ = guard.evaluate_agent_call(payload("research-lead", "planning-lead"), None)
    if ok or "cannot spawn" not in reason:
        errors.append("guard failed to block sibling-stage spawn")
    # Leaf cannot delegate.
    ok, _, _ = guard.evaluate_agent_call(payload("micro-reader", "research-worker"), None)
    if ok:
        errors.append("guard failed to block leaf delegation")
    # Unnamed child is blocked.
    ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", None), None)
    if ok:
        errors.append("guard failed to block unnamed Agent call")
    # Arithmetic malformed.
    bad = payload("orchestrator", "micro-reader", before=12)
    bad["tool_input"]["prompt"] = bad["tool_input"]["prompt"].replace("budget_after: 11", "budget_after: 12")
    ok, _, _ = guard.evaluate_agent_call(bad, None)
    if ok:
        errors.append("guard failed to reject malformed budget arithmetic")
    # Task class cannot change within one prompt.
    ok, _, state = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 6), None)
    if not ok:
        errors.append("guard rejected first SMALL call in class-drift test")
    else:
        ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "COMPLEX", 24), state)
        if ok:
            errors.append("guard failed to reject task-class change within one prompt")
    # Exhausted budget is a hard block. Build a small-budget ledger without relying on budget_before equality.
    small_state = None
    for i in range(6):
        ok, _, small_state = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", max(1, 6-i)), small_state)
        if not ok:
            errors.append(f"guard rejected valid SMALL call {i+1} of 6")
            break
    ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 1), small_state)
    if ok:
        errors.append("guard failed to block the 7th SMALL Agent call")
    # prompt_id is part of state partitioning.
    p1 = payload("orchestrator", "micro-reader")
    p2 = payload("orchestrator", "micro-reader")
    p2["prompt_id"] = "prompt-runtime-test-2"
    if guard._prompt_key(p1) == guard._prompt_key(p2):
        errors.append("guard prompt state key does not change across prompt_id")


class Inconclusive(Exception):
    """A check could not run in this environment; reported as INCONCLUSIVE, never PASS."""


def vault_agent_payload(parent: str, prompt: str) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "session_id": "runtime-test",
        "prompt_id": "prompt-runtime-test",
        "agent_type": parent,
        "tool_input": {"subagent_type": "vault-keeper", "prompt": prompt},
    }


def check_vault_guard() -> None:
    guard = load_guard()
    header = "VAULT OP: sync\ndirty: Inbox.md"
    ok, reason, state = guard.evaluate_agent_call(vault_agent_payload("orchestrator", header), None)
    if not ok:
        errors.append(f"agent guard rejected a valid vault-keeper call: {reason}")
        return
    if state.get("vault_consumed") != 1 or state.get("consumed", 0) != 0 or "class" in state:
        errors.append("vault-keeper call must increment vault_consumed only (not consumed/class)")
    # Missing or malformed header.
    for bad in ("sync the vault please", "VAULT OP: delete", "ORCHESTRATION CONTROL\nclass: SMALL"):
        ok, _, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", bad), None)
        if ok:
            errors.append(f"agent guard accepted a vault-keeper call without a valid VAULT OP header: {bad!r}")
    # Cap of 16 per prompt (1.10.0: milestone waves need more keeper calls).
    if guard.VAULT_CALL_CAP != 16:
        errors.append(f"VAULT_CALL_CAP should be 16, got {guard.VAULT_CALL_CAP}")
    for op in ("sync", "begin", "update", "finish", "roadmap", "plan", "wave"):
        ok, reason, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", f"VAULT OP: {op}"), None)
        if not ok:
            errors.append(f"agent guard rejected VAULT OP: {op}: {reason}")
    state = None
    for i in range(guard.VAULT_CALL_CAP):
        ok, _, state = guard.evaluate_agent_call(vault_agent_payload("orchestrator", "VAULT OP: update"), state)
        if not ok:
            errors.append(f"agent guard rejected vault-keeper call {i + 1} of {guard.VAULT_CALL_CAP}")
            break
    else:
        ok, _, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", "VAULT OP: update"), state)
        if ok:
            errors.append("agent guard failed to block the 17th vault-keeper call")
    # Only the orchestrator may spawn it.
    for parent in ("research-lead", "planning-lead", "implementation-lead", "testing-lead", "audit-lead",
                   "micro-reader", "vault-keeper", "test-runner"):
        ok, _, _ = guard.evaluate_agent_call(vault_agent_payload(parent, header), None)
        if ok:
            errors.append(f"{parent} was allowed to spawn vault-keeper")
    if guard.ALLOWED_CHILDREN.get("vault-keeper"):
        errors.append("vault-keeper must not be allowed to spawn anything")
    # Exhausted main budget does not block vault calls, and vault calls never consume it.
    exhausted = None
    for i in range(6):
        ok, _, exhausted = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 6 - i), exhausted)
    ok, _, after = guard.evaluate_agent_call(vault_agent_payload("orchestrator", header), exhausted)
    if not ok or after.get("consumed") != 6 or after.get("class") != "SMALL" or after.get("vault_consumed") != 1:
        errors.append("vault-keeper call must pass with an exhausted main budget and leave consumed/class unchanged")
    ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 1), after)
    if ok:
        errors.append("main budget exhaustion no longer blocks ordinary calls after a vault call")
    # A vault call before classification must not pin the task class.
    ok, _, state = guard.evaluate_agent_call(vault_agent_payload("orchestrator", header), None)
    ok2, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "COMPLEX", 24), state)
    if not ok2:
        errors.append("a vault call before classification blocked a later COMPLEX call")


def vault_hook_payload(tool: str, tool_input: dict, cwd: Path, agent_type: str | None = "vault-keeper") -> dict:
    data = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}
    if agent_type is not None:
        data["agent_type"] = agent_type
    return data


def _force_rmtree(path: Path) -> None:
    def fix(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=fix)
    else:
        shutil.rmtree(path, onerror=fix)


@contextlib.contextmanager
def temp_workspace():
    root = Path(tempfile.mkdtemp(prefix="vault-contract-")).resolve()
    try:
        yield root
    finally:
        _force_rmtree(root)


def check_vault_hook() -> None:
    hook = load_hook("vault_guard")
    missing_subcommands = {"wp-check", "wp-ready", "wp-set", "roadmap", "finish"} - set(hook.SUBCOMMANDS)
    if missing_subcommands:
        errors.append(f"vault_guard SUBCOMMANDS lacks the 1.10.0 milestone commands: {sorted(missing_subcommands)}")
    with temp_workspace() as project:
        (project / "project-vault").mkdir()
        (project / "src").mkdir()

        def verdict(tool, tool_input, agent="vault-keeper"):
            return hook.evaluate_vault_call(vault_hook_payload(tool, tool_input, project, agent), project)[0]

        inside = str(project / "project-vault" / "tasks" / "T-0001-x.md")
        for tool in ("Write", "Edit"):
            if not verdict(tool, {"file_path": inside}):
                errors.append(f"vault guard blocked an in-vault {tool}")
        if not verdict("Write", {"file_path": "project-vault/Inbox.md"}):
            errors.append("vault guard blocked a relative in-vault Write")
        blocked_writes = [
            str(project / "src" / "app.py"),
            str(project / "project-vault" / ".." / "src" / "app.py"),
            "project-vault/../src/app.py",
            str(project / "project-vault-evil" / "x.md"),
            str(project / "project-vault" / ".git" / "config"),
            str(project.parent / "elsewhere.md"),
            "",
        ]
        for target in blocked_writes:
            if verdict("Write", {"file_path": target}):
                errors.append(f"vault guard allowed a vault-keeper write to {target!r}")
        allowed_bash = [
            "py -3 .claude/hooks/vault_ctl.py status",
            "py -3 .claude/hooks/vault_ctl.py commit --actor claude -m \"claude(start): T-0007 Fix login (it's #2)\"",
            "py -3 .claude/hooks/vault_ctl.py next-id task",
        ]
        for command in allowed_bash:
            if not verdict("Bash", {"command": command}):
                errors.append(f"vault guard blocked a legitimate vault_ctl command: {command!r}")
        blocked_bash = [
            "git status",
            "git -C project-vault reset --hard",
            "py -3 .claude/hooks/vault_ctl.py status; rm -rf src",
            "py -3 .claude/hooks/vault_ctl.py status && echo x",
            "py -3 .claude/hooks/vault_ctl.py status | cat",
            "py -3 .claude/hooks/vault_ctl.py status > out.txt",
            "py -3 .claude/hooks/vault_ctl.py status $(whoami)",
            "py -3 .claude/hooks/vault_ctl.py status `whoami`",
            "py -3 .claude/hooks/vault_ctl.py commit --actor claude -m \"x $(whoami)\"",
            "py -3 .claude/hooks/vault_ctl.py --project C:/elsewhere status",
            "py -3 project-vault/hooks/vault_ctl.py status",
            "py -3 other/vault_ctl.py status",
            "python .claude/hooks/vault_ctl.py status",
            "py -3 .claude/hooks/vault_ctl.py status\nrm -rf src",
            "",
        ]
        for command in blocked_bash:
            if verdict("Bash", {"command": command}):
                errors.append(f"vault guard allowed a disallowed Bash command: {command!r}")
        # Other agents and unrelated events are untouched.
        for agent in ("implementation-lead", "implementation-worker", "orchestrator", None):
            if not verdict("Write", {"file_path": str(project / "src" / "app.py")}, agent):
                errors.append(f"vault guard interfered with agent {agent!r}")
            if not verdict("Bash", {"command": "git status; rm -rf x"}, agent):
                errors.append(f"vault guard interfered with Bash for agent {agent!r}")
        ok, _ = hook.evaluate_vault_call({"hook_event_name": "SessionStart", "agent_type": "vault-keeper"}, project)
        if not ok:
            errors.append("vault guard acted on a non-PreToolUse event")

        script = ROOT / "hooks" / "vault_guard.py"
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project)}

        def run_guard(stdin_text: str) -> int:
            return subprocess.run([sys.executable, str(script)], input=stdin_text, capture_output=True,
                                  text=True, timeout=20, env=env).returncode

        bad = json.dumps(vault_hook_payload("Write", {"file_path": str(project / "src" / "app.py")}, project))
        if run_guard(bad) != 2:
            errors.append("vault_guard.py must exit 2 on a violation")
        good = json.dumps(vault_hook_payload("Write", {"file_path": inside}, project))
        if run_guard(good) != 0:
            errors.append("vault_guard.py must exit 0 for an in-vault write")
        if run_guard("not json {{{") != 1:
            errors.append("vault_guard.py must exit 1 (non-blocking) when it cannot parse its input")
        broken = json.dumps({"hook_event_name": "PreToolUse", "agent_type": "vault-keeper",
                             "tool_name": "Write", "tool_input": "oops"})
        if run_guard(broken) != 2:
            errors.append("vault_guard.py must fail closed (exit 2) for vault-keeper on malformed input")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=contract-test", "-c", "user.email=test@example.invalid", "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", timeout=60, stdin=subprocess.DEVNULL,
    )


def _write_note(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _note(note_id: str, title: str, status: str, parents: str = "[]") -> str:
    kind = "issue" if note_id.startswith("I") else "task"
    return (f"---\ntype: {kind}\nid: {note_id}\ntitle: {title}\nstatus: {status}\nparents: {parents}\n"
            "related: []\ncreated: 2026-10-25T10:00\nsource: claude\n---\n## Problem\n## Log\n")


def _run_vault_cli(ctl: Path, project: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("CLAUDE_VAULT_DISABLE", None)
    env.pop("CLAUDE_PROJECT_DIR", None)
    return subprocess.run([sys.executable, str(ctl), "--project", str(project), *args], capture_output=True,
                          text=True, encoding="utf-8", timeout=60, env=env, input=stdin)


def check_vault_notes() -> None:
    ctl = load_hook("vault_ctl")
    with temp_workspace() as project:
        vault = project / "project-vault"
        _write_note(vault / "Inbox.md", "# Inbox\n\n## user-new\n- fix the thing\n- ? unclear\n\n## processed\n- -> [[I-0001-a]]\n")
        _write_note(vault / "issues" / "I-0001-login.md", _note("I-0001", "Login broken", "in-progress"))
        _write_note(vault / "issues" / "I-0002-logout.md", _note("I-0002", "Logout broken", "done"))
        _write_note(vault / "tasks" / "T-0001-fix.md",
                    _note("T-0001", "Fix both", "paused", '["[[I-0001-login]]", "[[I-0002-logout]]"]'))
        _write_note(vault / "tasks" / "T-0002-drop.md", _note("T-0002", "Dropped idea", "dropped", '["[[I-0001-login]]"]'))
        summary = ctl.open_items(project)
        ids = {item["id"] for item in summary["open"]}
        if ids != {"I-0001", "T-0001"}:
            errors.append(f"vault open items wrong: {sorted(ids)}")
        if summary["inbox_unprocessed"] != 1:
            errors.append(f"vault inbox count should ignore '?' bullets and processed items, got {summary['inbox_unprocessed']}")
        if set(summary["resume"]) != {"I-0001", "T-0001"}:
            errors.append(f"vault resume list wrong: {summary['resume']}")
        if ctl.next_id(project, "task") != "T-0003" or ctl.next_id(project, "issue") != "I-0003":
            errors.append("vault next-id did not return max+1")
        tree = ctl.render_tracker(ctl.load_notes(project))
        if tree.count("[[T-0001-fix]]") != 2:
            errors.append("tracker must list a multi-parent task under each parent")
        if "- [x] [[I-0002-logout]] (done)" not in tree or "- [-] [[T-0002-drop]] (dropped)" not in tree \
                or "- [ ] [[I-0001-login]] (in-progress)" not in tree:
            errors.append("tracker checkbox/status rendering is wrong")
        _write_note(vault / "Overview.md", "# P\n\nprose\n\n## Progress\n\n<!-- tracker:start -->\nold\n<!-- tracker:end -->\n\ntail\n")
        ctl.write_tracker(project)
        text = (vault / "Overview.md").read_text(encoding="utf-8")
        if "old" in text or "[[I-0001-login]]" not in text or "prose" not in text or "tail" not in text:
            errors.append("tracker regeneration did not replace only the marked region")
        meta = ctl.parse_frontmatter('---\ntitle: "Quoted: title"\nparents: ["[[A-1]]", "[[B-2]]"]\n---\nbody')
        if meta.get("title") != "Quoted: title" or ctl._wikilinks(meta.get("parents", "")) != ["A-1", "B-2"]:
            errors.append("vault frontmatter parser mishandled quotes or inline lists")


def check_vault_ctl() -> None:
    ctl = load_hook("vault_ctl")
    script = ROOT / "hooks" / "vault_ctl.py"
    have_git = shutil.which("git") is not None
    saved_disable = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        # --- checks that need no git ---
        with temp_workspace() as project:
            os.environ["CLAUDE_VAULT_DISABLE"] = "1"
            try:
                if ctl.ensure(project)["state"] != "disabled" or (project / "project-vault").exists():
                    errors.append("CLAUDE_VAULT_DISABLE=1 must yield state=disabled and create nothing")
                line = ctl.build_prompt_check(project)
                if line != "VAULT: disabled":
                    errors.append(f"prompt-check should report disabled, got {line!r}")
            finally:
                os.environ.pop("CLAUDE_VAULT_DISABLE", None)

        with temp_workspace() as project, temp_workspace() as no_git_bin:
            saved_path = os.environ.get("PATH", "")
            os.environ["PATH"] = str(no_git_bin)
            try:
                info = ctl.ensure(project)
                if info["state"] != "no-git":
                    errors.append(f"expected state=no-git without git on PATH, got {info}")
                st = ctl.status(project)
                if st["mode"] != "no-git" or st["count"] != 0:
                    errors.append(f"no-git status should start clean, got {st}")
                note = project / "project-vault" / "Inbox.md"
                time.sleep(0.05)
                note.write_text(note.read_text(encoding="utf-8") + "- new\n", encoding="utf-8")
                if ctl.status(project)["dirty"] != ["Inbox.md"]:
                    errors.append("no-git mode failed to detect an mtime change")
                time.sleep(0.05)
                code, text = ctl.commit(project, "user", None)
                if code != 0 or text != "no-git-synced" or ctl.status(project)["count"] != 0:
                    errors.append("no-git commit did not mark the vault synced")
                line = ctl.build_prompt_check(project)
                if line != "VAULT: clean":
                    errors.append(f"no-git prompt-check should be clean after sync, got {line!r}")
            finally:
                os.environ["PATH"] = saved_path

        if not have_git:
            raise Inconclusive("git is not available: git-backed vault checks (worktree, standalone, commit, recovery) were not run")

        # --- git-backed checks ---
        with temp_workspace() as project:
            _git(project, "init", "-q", "-b", "main")
            _write_note(project / "a.txt", "hello\n")
            _git(project, "add", "a.txt")
            _git(project, "commit", "-q", "-m", "init")
            head_before = _git(project, "rev-parse", "HEAD").stdout.strip()
            status_before = _git(project, "status", "--porcelain").stdout
            info = ctl.ensure(project)
            vault = project / "project-vault"
            if info["state"] != "created":
                errors.append(f"fresh repo should yield state=created, got {info}")
                return
            if _git(project, "rev-parse", "--verify", "-q", "refs/heads/obsidian").returncode != 0:
                errors.append("obsidian branch was not created")
            exclude = _git(project, "rev-parse", "--git-path", "info/exclude").stdout.strip()
            exclude_path = Path(exclude) if Path(exclude).is_absolute() else project / exclude
            if "/project-vault/" not in exclude_path.read_text(encoding="utf-8").splitlines():
                errors.append("/project-vault/ missing from info/exclude")
            if _git(project, "rev-parse", "HEAD").stdout.strip() != head_before \
                    or _git(project, "symbolic-ref", "--short", "HEAD").stdout.strip() != "main" \
                    or _git(project, "status", "--porcelain").stdout != status_before \
                    or _git(project, "diff", "--cached", "--quiet").returncode != 0:
                errors.append("vault creation changed the user's branch, HEAD, index, or working tree")
            history = _git(vault, "log", "--format=%s").stdout.splitlines()
            if history != ["claude(boot): initialize vault"]:
                errors.append(f"vault log should hold exactly the boot commit, got {history}")
            if sorted(_git(vault, "ls-files").stdout.split()) != [".gitignore", ".vault-schema", "Inbox.md", "Overview.md", "ROADMAP.md"]:
                errors.append("vault seed files are not exactly .gitignore, .vault-schema, Inbox.md, Overview.md, ROADMAP.md")
            if ctl.ensure(project)["state"] != "existing":
                errors.append("second ensure must be idempotent (state=existing)")
            if _git(vault, "log", "--format=%s").stdout.splitlines() != history:
                errors.append("second ensure created commits")

            overview = vault / "Overview.md"
            overview.write_text(overview.read_text(encoding="utf-8") + "user line\n", encoding="utf-8")
            _write_note(vault / ".obsidian" / "app.json", "{}\n")
            st = ctl.status(project)
            if st["dirty"] != ["Overview.md"] or st["branch"] != "obsidian" or st["project_branch"] != "main":
                errors.append(f"vault status should list only Overview.md as dirty on obsidian, got {st}")
            if "user line" not in ctl.diff(project):
                errors.append("vault diff does not show the user edit")
            if not ctl.build_prompt_check(project).startswith("VAULT: dirty (1 files: Overview.md"):
                errors.append("prompt-check did not report the dirty file")
            code, text = ctl.commit(project, "user", None)
            author = _git(vault, "log", "-1", "--format=%an").stdout.strip()
            if code != 0 or author != "vault-user" or ctl.status(project)["count"] != 0:
                errors.append(f"user commit failed: code={code} text={text!r} author={author!r}")
            if _git(vault, "ls-files", ".obsidian/app.json").stdout.strip() != ".obsidian/app.json":
                errors.append("commit --actor user should snapshot .obsidian config together with the edit")
            code, text = ctl.commit(project, "claude", "claude(organize): noop")
            if code != 0 or text != "nothing-to-commit":
                errors.append(f"empty claude commit should report nothing-to-commit, got {code} {text!r}")
            _write_note(vault / "tasks" / "T-0001-x.md", _note("T-0001", "X", "in-progress"))
            code, _ = ctl.commit(project, "claude", "claude(start): T-0001 X")
            if code != 0 or _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(start): T-0001 X":
                errors.append("claude commit did not record the expected message")
            if _git(project, "rev-parse", "HEAD").stdout.strip() != head_before \
                    or _git(project, "status", "--porcelain").stdout != status_before:
                errors.append("vault commits changed the user's HEAD or working tree")

            commits_before = len(_git(vault, "log", "--format=%h").stdout.split())
            _force_rmtree(vault)
            info = ctl.ensure(project)
            if info["state"] != "reattached":
                errors.append(f"deleted vault directory should reattach, got {info}")
            elif len(_git(vault, "log", "--format=%h").stdout.split()) != commits_before \
                    or not (vault / "tasks" / "T-0001-x.md").exists():
                errors.append("reattached vault lost history or files")

            line = ctl.build_session_start(project)
            if not line.startswith("VAULT: existing | dirty=0 | open=1") or "OPEN: T-0001 in-progress X" not in line:
                errors.append(f"session-start summary unexpected: {line!r}")

        # Standalone nested repo: not a git repo, and unborn HEAD.
        with temp_workspace() as project:
            if ctl.ensure(project)["state"] != "standalone":
                errors.append("non-git project should yield state=standalone")
            vault = project / "project-vault"
            if _git(vault, "symbolic-ref", "--short", "HEAD").stdout.strip() != "obsidian":
                errors.append("standalone vault is not on branch obsidian")
            if ctl.ensure(project)["state"] != "existing":
                errors.append("standalone ensure is not idempotent")
            _git(vault, "checkout", "-q", "-b", "scratch")
            code, _ = ctl.commit(project, "claude", "claude(organize): wrong branch")
            if code != 2:
                errors.append(f"commit on a non-obsidian vault HEAD must exit 2, got {code}")
            proc = _run_vault_cli(script, project, "commit", "--actor", "claude", "-m", "claude(organize): wrong branch")
            if proc.returncode != 2:
                errors.append(f"vault_ctl.py commit CLI must exit 2 on the wrong branch, got {proc.returncode}")
        with temp_workspace() as project:
            _git(project, "init", "-q", "-b", "main")
            if ctl.ensure(project)["state"] != "standalone":
                errors.append("unborn-HEAD repo should yield state=standalone")

        # Hook entry points: valid JSON and exit 0, even when the vault is broken or missing.
        with temp_workspace() as project:
            for kind, event in (("session-start", "SessionStart"), ("prompt-check", "UserPromptSubmit")):
                proc = _run_vault_cli(script, project, kind)
                try:
                    out = json.loads(proc.stdout)["hookSpecificOutput"]
                except (ValueError, KeyError):
                    errors.append(f"vault_ctl.py {kind} did not print valid hook JSON: {proc.stdout!r}")
                    continue
                if proc.returncode != 0 or out.get("hookEventName") != event \
                        or not out.get("additionalContext", "").startswith("VAULT:"):
                    errors.append(f"vault_ctl.py {kind} output/exit unexpected: rc={proc.returncode} {out}")
        with temp_workspace() as project:
            vault = project / "project-vault"
            vault.mkdir()
            (vault / ".git").write_text("gitdir: " + str(project / "does-not-exist") + "\n", encoding="utf-8")
            for kind in ("session-start", "prompt-check"):
                proc = _run_vault_cli(script, project, kind)
                try:
                    context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
                except (ValueError, KeyError):
                    errors.append(f"broken vault: {kind} did not print valid JSON: {proc.stdout!r}")
                    continue
                if proc.returncode != 0 or not context.startswith("VAULT: unavailable"):
                    errors.append(f"broken vault: {kind} should exit 0 with VAULT: unavailable, got rc={proc.returncode} {context!r}")
            proc = _run_vault_cli(script, project, "prompt-check", stdin="not json")
            if proc.returncode != 0:
                errors.append("prompt-check must exit 0 on garbage stdin")
        with temp_workspace() as project:
            proc = _run_vault_cli(script, project, "prompt-check")
            context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            if proc.returncode != 0 or not context.startswith("VAULT: unavailable"):
                errors.append(f"prompt-check without a vault should report unavailable, got {context!r}")
    finally:
        os.environ.pop("CLAUDE_VAULT_DISABLE", None)
        if saved_disable is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved_disable


def _make_dir_link(link: Path, target: Path) -> bool:
    """Create a symlink (or a Windows junction) from link to target; False when neither is permitted."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        return proc.returncode == 0
    return False


def check_vault_guard_scope() -> None:
    hook = load_hook("vault_guard")
    ctl_path = ROOT / "hooks" / "vault_ctl.py"
    with temp_workspace() as project, temp_workspace() as outside:
        vault = project / "project-vault"
        (vault / "tasks").mkdir(parents=True)
        (vault / ".git").mkdir()
        (project / "src").mkdir()
        (outside / "secret.md").write_text("x", encoding="utf-8")

        def verdict(tool, tool_input, agent="vault-keeper"):
            return hook.evaluate_vault_call(vault_hook_payload(tool, tool_input, project, agent), project)[0]

        v = str(vault)
        allowed = [
            ("Read", {"file_path": v + "/tasks/T-0001-x.md"}),
            ("Read", {"file_path": "project-vault/Inbox.md"}),
            ("Grep", {"pattern": "status", "path": v}),
            ("Grep", {"pattern": "status", "path": "project-vault/tasks"}),
            ("Glob", {"pattern": "tasks/*.md", "path": v}),
            ("Glob", {"pattern": "**/*.md", "path": "project-vault"}),
            ("Write", {"file_path": v + "/tasks/T-0002-y.md"}),
        ]
        for tool, tool_input in allowed:
            if not verdict(tool, tool_input):
                errors.append(f"vault guard blocked legitimate {tool} {tool_input}")
        denied = [
            ("Read", {"file_path": str(project / "src" / "app.py")}),
            ("Read", {"file_path": v + "/../src/app.py"}),
            ("Read", {"file_path": v + "/.git/config"}),
            ("Read", {"file_path": str(outside / "secret.md")}),
            ("Read", {}),
            ("Read", {"path": v}),
            ("Grep", {"pattern": "x"}),
            ("Grep", {"pattern": "x", "path": str(project)}),
            ("Grep", {"pattern": "x", "path": v + "/.git"}),
            ("Grep", {"pattern": "x", "path": ".."}),
            ("Glob", {"pattern": "**/*.md"}),
            ("Glob", {"pattern": "**/*.md", "path": str(project)}),
            ("Glob", {"pattern": "../src/*.py", "path": v}),
            ("Glob", {"pattern": str(project / "src" / "*.py"), "path": v}),
            ("Glob", {"pattern": ".git/*", "path": v}),
            ("Glob", {"path": v}),
            ("Read", "oops"),
        ]
        for tool, tool_input in denied:
            if verdict(tool, tool_input):
                errors.append(f"vault guard allowed {tool} {tool_input!r}")
        for tool in ("WebFetch", "WebSearch", "Agent", "TodoWrite", "NotebookEdit", ""):
            if verdict(tool, {"url": "http://x"}):
                errors.append(f"vault guard allowed unknown tool {tool!r} for vault-keeper")
            if not verdict(tool, {"url": "http://x"}, "implementation-worker"):
                errors.append(f"vault guard interfered with tool {tool!r} for another agent")
        for tool in ("Read", "Grep", "Glob"):
            if not verdict(tool, {"path": str(project)}, "implementation-worker"):
                errors.append(f"vault guard interfered with {tool} for another agent")

        # Symlink / junction escape out of the vault.
        link = vault / "escape"
        if _make_dir_link(link, outside):
            for tool, tool_input in (("Read", {"file_path": str(link / "secret.md")}),
                                     ("Grep", {"pattern": "x", "path": str(link)}),
                                     ("Write", {"file_path": str(link / "new.md")})):
                if verdict(tool, tool_input):
                    errors.append(f"vault guard allowed {tool} through a link escaping the vault")
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, stdin=subprocess.DEVNULL)
            else:
                link.unlink()

        controller = ".claude/hooks/vault_ctl.py"
        for command in (f"py -3 {controller} new --kind task --status in-progress -m \"Fix login\"",
                        f"py -3 {project.as_posix()}/{controller} status",
                        f"py -3 {controller} commit --actor claude -m \"claude(new): T-0001 Fix\""):
            if not verdict("Bash", {"command": command}):
                errors.append(f"vault guard blocked legitimate command {command!r}")
        for command in (f"py -3 {controller} --pro {outside} status",
                        f"py -3 {controller} --proj {outside} status",
                        f"py -3 {controller} --project={outside} status",
                        f"py -3 {controller} status --pro x",
                        f"py -3 {controller} status --pr x",
                        f"py -3 {controller} new --kind task --project x",
                        f"py -3 {controller}",
                        f"py -3 {controller} ensure",
                        f"py -3 {controller} status\nid",
                        f"py -3 hooks/vault_ctl.py status",
                        f"py -3 {outside.as_posix()}/.claude/hooks/vault_ctl.py status",
                        f"py -3 {ctl_path.as_posix()} status" if ctl_path.parent.parent != project / ".claude" else "x",
                        f"py -3 project-vault/.claude/hooks/vault_ctl.py status"):
            if verdict("Bash", {"command": command}):
                errors.append(f"vault guard allowed disallowed command {command!r}")

    # argparse must reject an abbreviated global flag instead of treating it as --project.
    with temp_workspace() as project:
        for argv in (["--pro", str(project), "status"], ["--proj", str(project), "status"]):
            proc = subprocess.run([sys.executable, str(ROOT / "hooks" / "vault_ctl.py"), *argv],
                                  capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            if proc.returncode == 0:
                errors.append(f"vault_ctl accepted abbreviated flag {argv[0]!r}")
        proc = subprocess.run([sys.executable, str(ROOT / "hooks" / "vault_ctl.py"), "--project", str(project),
                               "commit", "--act", "user"], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL)
        if proc.returncode == 0:
            errors.append("vault_ctl accepted an abbreviated subcommand flag (--act)")


def check_vault_exclude() -> None:
    if shutil.which("git") is None:
        raise Inconclusive("git is not available")
    ctl = load_hook("vault_ctl")
    saved = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        def exclude_lines(repo: Path) -> list[str]:
            path = repo / ".git" / "info" / "exclude"
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        # Unborn HEAD host repository.
        with temp_workspace() as project:
            _git(project, "init", "-q")
            state = ctl.ensure(project)["state"]
            if state != "standalone":
                errors.append(f"unborn-HEAD host should yield a standalone vault, got {state}")
            if "/project-vault/" not in exclude_lines(project):
                errors.append("standalone vault in an unborn-HEAD repo was not excluded")
            if _git(project, "status", "--porcelain").stdout.strip():
                errors.append("host repo status is not clean after standalone ensure")
        # Existing non-empty plain vault inside a host repo that has a commit.
        with temp_workspace() as project:
            _git(project, "init", "-q")
            (project / "a.txt").write_text("a", encoding="utf-8")
            _git(project, "add", "-A")
            _git(project, "commit", "-q", "-m", "init")
            _write_note(project / "project-vault" / "Notes.md", "# mine\n")
            state = ctl.ensure(project)["state"]
            if state != "standalone" or "/project-vault/" not in exclude_lines(project):
                errors.append(f"non-empty plain vault must become excluded standalone, got {state}")
            if _git(project, "status", "--porcelain").stdout.strip():
                errors.append("host repo status changed after non-empty vault ensure")
        # Project nested below the host repository root.
        with temp_workspace() as host:
            _git(host, "init", "-q")
            nested = host / "apps" / "web"
            nested.mkdir(parents=True)
            _write_note(nested / "project-vault" / "Notes.md", "# mine\n")
            ctl.ensure(nested)
            if "/apps/web/project-vault/" not in exclude_lines(host):
                errors.append(f"nested project exclude pattern wrong: {exclude_lines(host)}")
            if _git(host, "status", "--porcelain").stdout.strip():
                errors.append("host repo status changed after nested ensure")
        # Non-git host: no repository is created or modified outside the vault.
        with temp_workspace() as project:
            state = ctl.ensure(project)["state"]
            if state != "standalone" or (project / ".git").exists() or (project / ".gitignore").exists():
                errors.append(f"non-git host must only get a standalone vault, got {state}")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


def check_vault_plain_manifest() -> None:
    ctl = load_hook("vault_ctl")
    saved = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault)
            ctl._write_manifest(vault)

            def dirty() -> list[str]:
                return ctl.status(project)["dirty"]

            if ctl.status(project)["mode"] != "no-git" or dirty():
                errors.append(f"freshly synced plain vault should be clean, got {dirty()}")
            for rel in (".obsidian/app.json", ".trash/old.md", ".vault.lock.reclaim", ".vault-synced"):
                _write_note(vault / rel, "ui state")
            if dirty():
                errors.append(f"ignored paths must not make a plain vault dirty: {dirty()}")
            _write_note(vault / "tasks" / "T-0001-a.md", "aaaa")
            if dirty() != ["tasks/T-0001-a.md"]:
                errors.append(f"added file not detected: {dirty()}")
            ctl.commit(project, "user", None)
            if dirty():
                errors.append("commit did not sync the plain vault")
            _write_note(vault / "tasks" / "T-0001-a.md", "bbbb")  # same size, different content
            if dirty() != ["tasks/T-0001-a.md"]:
                errors.append(f"same-size modification not detected: {dirty()}")
            ctl.commit(project, "user", None)
            (vault / "tasks" / "T-0001-a.md").rename(vault / "tasks" / "T-0001-b.md")
            if dirty() != ["tasks/T-0001-a.md", "tasks/T-0001-b.md"]:
                errors.append(f"rename not reported as delete plus add: {dirty()}")
            ctl.commit(project, "user", None)
            (vault / "tasks" / "T-0001-b.md").unlink()
            if dirty() != ["tasks/T-0001-b.md"]:
                errors.append(f"deletion not detected: {dirty()}")
            ctl.commit(project, "user", None)
            if dirty():
                errors.append("plain vault not clean after syncing a deletion")
            for label, writer in (("corrupt", lambda: _write_note(vault / ctl.MANIFEST_NAME, "{not json")),
                                  ("corrupt", lambda: _write_note(vault / ctl.MANIFEST_NAME, '{"version": 1, "files": 3}')),
                                  ("missing", lambda: (vault / ctl.MANIFEST_NAME).unlink())):
                writer()
                info = ctl.status(project)
                if info["count"] == 0 or info["manifest"] != label:
                    errors.append(f"{label} manifest must read dirty, got {info}")
                ctl.commit(project, "user", None)
                if dirty():
                    errors.append(f"commit did not recover from a {label} manifest")
            for path in list(vault.rglob("*")):
                if path.is_file():
                    path.unlink()
            if ctl.status(project)["count"] == 0:
                errors.append("an emptied vault without a manifest must not read clean")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


def check_vault_new_and_lock() -> None:
    ctl = load_hook("vault_ctl")
    script = ROOT / "hooks" / "vault_ctl.py"
    saved = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        # Lock semantics: live owner blocks, dead owner and expired lease recover.
        with temp_workspace() as workspace:
            lock_path = workspace / ".vault.lock"
            with ctl._VaultLock(lock_path, timeout=2):
                try:
                    with ctl._VaultLock(lock_path, timeout=0.3):
                        errors.append("a live lock was acquired by a second holder")
                except ctl.VaultError:
                    pass
                if not lock_path.exists():
                    errors.append("a contender removed a live lock")
            if lock_path.exists():
                errors.append("lock file left behind after release")
            dead = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
            dead.wait()
            lock_path.write_text(json.dumps({"pid": dead.pid, "token": "x", "lease_until": time.time() + 600}))
            with ctl._VaultLock(lock_path, timeout=3):
                pass
            lock_path.write_text(json.dumps({"pid": os.getpid(), "token": "x", "lease_until": time.time() - 5}))
            with ctl._VaultLock(lock_path, timeout=3):
                pass
            lock_path.write_text(json.dumps({"pid": os.getpid(), "token": "x", "lease_until": time.time() + 600}))
            try:
                with ctl._VaultLock(lock_path, timeout=0.3):
                    errors.append("a lock held by a live pid with a valid lease was reclaimed")
            except ctl.VaultError:
                pass

        # 20 concurrent `new` processes against a no-git vault.
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault)
            ctl._write_manifest(vault)
            env = {k: v for k, v in os.environ.items() if k not in {"CLAUDE_VAULT_DISABLE", "CLAUDE_PROJECT_DIR"}}
            procs = []
            for index in range(20):
                kind = "task" if index % 2 else "issue"
                procs.append(subprocess.Popen(
                    [sys.executable, str(script), "--project", str(project), "new", "--kind", kind, "-m", f"Concurrent {index}"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env))
            ids = []
            for proc in procs:
                out, err = proc.communicate(timeout=180)
                if proc.returncode != 0:
                    errors.append(f"concurrent `new` failed: {err.strip()[-200:]}")
                else:
                    ids.append(json.loads(out)["id"])
            if sorted(ids) != sorted({f"T-{n:04d}" for n in range(1, 11)} | {f"I-{n:04d}" for n in range(1, 11)}):
                errors.append(f"concurrent `new` ids not unique and contiguous: {sorted(ids)}")
            notes = list((vault / "tasks").glob("T-*.md")) + list((vault / "issues").glob("I-*.md"))
            if len(notes) != 20 or any(not ctl.parse_frontmatter(p.read_text(encoding="utf-8")).get("id") for p in notes):
                errors.append("concurrent `new` lost or corrupted notes")
            leftovers = [p.name for p in vault.rglob("*") if ".tmp-" in p.name or p.name.startswith(".vault.lock")]
            if leftovers:
                errors.append(f"concurrent `new` left temp/lock files: {leftovers}")
            if ctl.status(project)["count"] != 0:
                errors.append("plain vault should be synced after `new`")
            # `new` refuses to swallow user edits into its own sync.
            _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
            proc = _run_vault_cli(script, project, "new", "--kind", "task", "-m", "Blocked")
            if proc.returncode == 0 or "uncommitted" not in proc.stderr:
                errors.append("`new` must refuse while the vault has uncommitted user edits")

        if shutil.which("git") is not None:
            with temp_workspace() as project:
                _git(project, "init", "-q")
                (project / "a.txt").write_text("a", encoding="utf-8")
                _git(project, "add", "-A")
                _git(project, "commit", "-q", "-m", "init")
                ctl.ensure(project)
                vault = project / "project-vault"
                first = _run_vault_cli(script, project, "new", "--kind", "issue", "-m", "Login broken")
                second = _run_vault_cli(script, project, "new", "--kind", "task", "--parent", "I-0001", "-m", "Fix login")
                if first.returncode != 0 or second.returncode != 0:
                    errors.append(f"git-mode `new` failed: {first.stderr.strip()} {second.stderr.strip()}")
                else:
                    task = next((vault / "tasks").glob("T-0001-*.md"), None)
                    meta = ctl.parse_frontmatter(task.read_text(encoding="utf-8")) if task else {}
                    if meta.get("parents") != '["[[I-0001-login-broken]]"]' or meta.get("status") != "in-progress":
                        errors.append(f"git-mode `new` wrote unexpected frontmatter: {meta}")
                    if _git(vault, "status", "--porcelain").stdout.strip() or \
                            _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(new): T-0001 Fix login":
                        errors.append("git-mode `new` must leave the vault committed")
                _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
                if _run_vault_cli(script, project, "new", "--kind", "task", "-m", "Blocked").returncode == 0:
                    errors.append("git-mode `new` must refuse while the vault is dirty")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


def _scheduling_note(note_id: str, status: str, deps: tuple = (), scope: list | None = None, priority: str = "",
                     related: str = "[]") -> str:
    kind = "issue" if note_id.startswith("I") else "task"
    lines = [f"type: {kind}", f"id: {note_id}", f"title: {note_id} title", f"status: {status}", "parents: []",
             f"related: {related}"]
    if deps:
        lines.append("depends_on: [" + ", ".join(f'"{d}"' for d in deps) + "]")
    if priority:
        lines.append(f"priority: {priority}")
    if scope is not None:
        lines.append("write_scope: [" + ", ".join(f'"{s}"' for s in scope) + "]")
    return "---\n" + "\n".join(lines) + "\ncreated: 2026-10-25T10:00\nsource: claude\n---\n## Problem\n## Log\n"


def _queue_of(ctl, project: Path) -> tuple[dict, dict]:
    result = ctl.compute_queue(ctl.load_notes(project))
    return {row["id"]: row["derived"] for row in result["queue"]}, result


def check_vault_v2() -> None:
    ctl = load_hook("vault_ctl")
    script = ROOT / "hooks" / "vault_ctl.py"
    saved = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        def put(project: Path, *notes: tuple) -> None:
            for args in notes:
                _write_note(project / "project-vault" / "tasks" / f"{args[0]}-x.md", _scheduling_note(*args))

        # Dependency graph: ready vs waiting; `related` never blocks; planned is not auto-queued.
        with temp_workspace() as project:
            put(project,
                ("T-0001", "done", (), []), ("T-0002", "queued", ("T-0001",), ["src/a"]),
                ("T-0003", "queued", ("T-0002",), ["src/b"]), ("T-0004", "queued", ("T-0099",), ["lib"]),
                ("T-0005", "queued", ("T-0006",), ["c5"]), ("T-0006", "queued", ("T-0005",), ["c6"]),
                ("T-0007", "queued", (), ["docs"], "", '["[[T-0003-x]]"]'),
                ("T-0008", "planned", (), ["other"]), ("T-0009", "queued", ("T-0008",), ["other2"]))
            state, result = _queue_of(ctl, project)
            expected = {"T-0002": "ready", "T-0003": "waiting-dependency", "T-0004": "waiting-dependency",
                        "T-0005": "waiting-dependency", "T-0006": "waiting-dependency", "T-0007": "ready",
                        "T-0009": "waiting-dependency"}
            if state != expected:
                errors.append(f"vault queue derived states wrong: {state}")
            problems = " | ".join(result["problems"])
            if "T-0004 depends on missing T-0099" not in problems or "cycle: T-0005 -> T-0006 -> T-0005" not in problems:
                errors.append(f"vault queue did not report the missing dependency and the cycle: {problems!r}")
            proc = _run_vault_cli(script, project, "queue")
            if proc.returncode != 0 or json.loads(proc.stdout)["counts"]["ready"] != 2:
                errors.append(f"`queue` CLI failed or miscounted: {proc.stdout!r} {proc.stderr.strip()}")
            (project / "project-vault" / "tasks" / "T-0002-x.md").write_text(
                _scheduling_note("T-0002", "done", ("T-0001",), ["src/a"]), encoding="utf-8")
            if _queue_of(ctl, project)[0].get("T-0003") != "ready":
                errors.append("completing a dependency did not unlock its dependent")

        # Write-scope conflicts and serial (empty-scope) behavior, priority order.
        with temp_workspace() as project:
            put(project,
                ("T-0010", "in-progress", (), ["src"]), ("T-0011", "queued", (), ["src/app"]),
                ("T-0012", "queued", (), ["docs"]), ("T-0013", "queued", (), ["docs/guide"]),
                ("T-0014", "queued", (), []), ("T-0015", "queued", (), ["srcother"], "low"),
                ("T-0016", "queued", (), ["lib"], "urgent"), ("T-0017", "in-progress", (), ["zzz"]))
            state, _ = _queue_of(ctl, project)
            expected = {"T-0011": "waiting-conflict", "T-0012": "ready", "T-0013": "waiting-conflict",
                        "T-0014": "waiting-conflict", "T-0015": "ready", "T-0016": "ready"}
            if state != expected:
                errors.append(f"vault write_scope conflict states wrong: {state}")
        with temp_workspace() as project:
            put(project, ("T-0020", "queued", (), []), ("T-0021", "queued", (), ["docs"]),
                ("T-0022", "queued", (), ["."], "urgent"))
            state, result = _queue_of(ctl, project)
            if [r["id"] for r in result["queue"]] != ["T-0022", "T-0020", "T-0021"] or \
                    list(state.values()) != ["ready", "waiting-conflict", "waiting-conflict"]:
                errors.append(f"vault empty-scope/root-scope serial behavior wrong: {result['queue']}")

        # v1 notes stay valid; a v1 vault migrates once and only adds the marker and folders.
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault, fresh=False)
            v1 = _note("T-0001", "Old task", "paused", '["[[I-0001-old]]"]')
            _write_note(vault / "tasks" / "T-0001-old.md", v1)
            _write_note(vault / "issues" / "I-0001-old.md", _note("I-0001", "Old issue", "in-progress"))
            ctl._write_manifest(vault)
            old = ctl.load_notes(project)
            if any(n["depends_on"] or n["write_scope"] or n["priority"] for n in old):
                errors.append("v1 notes gained scheduling fields when parsed")
            saved_path = os.environ.get("PATH", "")
            with temp_workspace() as no_git_bin:
                os.environ["PATH"] = str(no_git_bin)  # plain (no-git) vault: manifest-based change detection
                try:
                    info = ctl.ensure(project)
                    again = ctl.ensure(project)
                finally:
                    os.environ["PATH"] = saved_path
            if info.get("migrated") != "schema 3" or (vault / ".vault-schema").read_text(encoding="utf-8").strip() != "3" \
                    or not (vault / "events").is_dir() or not (vault / "views").is_dir() \
                    or not (vault / "milestones").is_dir() or not (vault / "ROADMAP.md").is_file():
                errors.append(f"v1 -> v3 migration did not add the marker, folders and ROADMAP.md: {info}")
            if (vault / "tasks" / "T-0001-old.md").read_text(encoding="utf-8") != v1 or ctl.load_notes(project) != old:
                errors.append("migration altered v1 notes")
            if "migrated" in again or ctl.status(project)["count"] != 0:
                errors.append("second ensure re-ran the migration or left the vault dirty")
            if ctl.compute_queue(old)["queue"] or ctl.open_items(project)["resume"] != ["I-0001", "T-0001"]:
                errors.append("v1 notes behave differently after migration")

        # `new` flags, events, multiple in-progress, queue view regeneration (plain vault).
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault)
            ctl._write_manifest(vault)
            first = _run_vault_cli(script, project, "new", "--kind", "task", "--status", "in-progress", "-m", "Alpha")
            second = _run_vault_cli(script, project, "new", "--kind", "task", "--status", "in-progress", "-m", "Beta",
                                    "--write-scope", "src/b")
            third = _run_vault_cli(script, project, "new", "--kind", "task", "--status", "queued", "-m", "Gamma",
                                   "--depends-on", "T-0001,T-0002", "--priority", "high", "--milestone", "v2.0",
                                   "--write-scope", "docs,lib/x")
            if first.returncode or second.returncode or third.returncode:
                errors.append(f"`new` with scheduling flags failed: {first.stderr} {second.stderr} {third.stderr}")
                return
            statuses = {n["id"]: n["status"] for n in ctl.load_notes(project)}
            if statuses != {"T-0001": "in-progress", "T-0002": "in-progress", "T-0003": "queued"}:
                errors.append(f"several in-progress notes were not kept: {statuses}")
            gamma = next(n for n in ctl.load_notes(project) if n["id"] == "T-0003")
            if (gamma["depends_on"], gamma["priority"], gamma["milestone"], gamma["write_scope"]) != \
                    (["T-0001", "T-0002"], "high", "v2.0", ["docs", "lib/x"]):
                errors.append(f"`new` wrote unexpected scheduling fields: {gamma}")
            for bad in (("--depends-on", "T-0099"), ("--priority", "huge"), ("--write-scope", "../x"),
                        ("--write-scope", "/abs"), ("--milestone", "a b!")):
                if _run_vault_cli(script, project, "new", "--kind", "task", "-m", "Bad", *bad).returncode == 0:
                    errors.append(f"`new` accepted invalid {bad}")
            events_path = vault / "events" / "events.jsonl"
            logged = _run_vault_cli(script, project, "log-event", "--entity", "T-0001", "--type", "paused",
                                    "--actor", "user", "--from", "in-progress", "--to", "paused", "-m", "User paused")
            rejected = [_run_vault_cli(script, project, "log-event", "--entity", "T-0099", "--type", "x", "--actor", "user",
                                       "-m", "s"),
                        _run_vault_cli(script, project, "log-event", "--entity", "T-0001", "--type", "x", "--actor", "bob",
                                       "-m", "s"),
                        _run_vault_cli(script, project, "log-event", "--entity", "T-0001", "--type", "x", "--actor", "user",
                                       "--to", "flying", "-m", "s")]
            if logged.returncode or any(proc.returncode == 0 for proc in rejected):
                errors.append("`log-event` rejected a valid event or accepted an invalid one")
            events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
            keys = {"id", "ts", "entity", "type", "actor", "from", "to", "summary"}
            if [e["id"] for e in events] != ["E-000001", "E-000002", "E-000003", "E-000004"] or \
                    any(set(e) != keys for e in events) or \
                    [(e["entity"], e["type"]) for e in events] != [("T-0001", "created"), ("T-0002", "created"),
                                                                    ("T-0003", "created"), ("T-0001", "paused")]:
                errors.append(f"events were not appended exactly once per operation: {events}")
            if ctl.status(project)["count"] != 0:
                errors.append("`log-event` should leave a clean plain vault synced")

            (vault / "tasks" / "T-0001-alpha.md").write_text(
                (vault / "tasks" / "T-0001-alpha.md").read_text(encoding="utf-8").replace(
                    "status: in-progress", "status: done"), encoding="utf-8")
            ctl._write_manifest(vault)
            ctl.write_tracker(project)
            ctl._write_manifest(vault)
            view = vault / "views" / "queue.md"
            _write_note(view, "# My queue\nuser top\n\n<!-- queue:start -->\nstale\n<!-- queue:end -->\n\nuser bottom\n")
            ctl._write_manifest(vault)
            proc = _run_vault_cli(script, project, "queue", "--write-view")
            text = view.read_text(encoding="utf-8")
            if proc.returncode or "stale" in text or "user top" not in text or "user bottom" not in text \
                    or "flowchart LR" not in text or "T_0001 --> T_0003" not in text or "**waiting-dependency**" not in text:
                errors.append(f"`queue --write-view` did not regenerate only the marked region: {text!r} {proc.stderr.strip()}")
            if json.loads(proc.stdout).get("commit") != "no-git-synced":
                errors.append("`queue --write-view` should sync a clean plain vault")
            _run_vault_cli(script, project, "queue", "--write-view")
            if view.read_text(encoding="utf-8") != text:
                errors.append("`queue --write-view` is not idempotent")
            _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
            proc = _run_vault_cli(script, project, "queue", "--write-view")
            if json.loads(proc.stdout).get("commit") != "deferred" or ctl.status(project)["dirty"] != ["Inbox.md"]:
                errors.append("`queue --write-view` must not sync user edits into its own commit")
            view.unlink()
            _run_vault_cli(script, project, "queue", "--write-view")
            if "<!-- queue:start -->" not in view.read_text(encoding="utf-8"):
                errors.append("`queue --write-view` did not create a missing view file")

        # Git: the migration commit, idempotence, and deferral while the vault holds user edits.
        if shutil.which("git") is not None:
            with temp_workspace() as project:
                _git(project, "init", "-q", "-b", "main")
                _write_note(project / "a.txt", "a\n")
                _git(project, "add", "a.txt")
                _git(project, "commit", "-q", "-m", "init")
                ctl.ensure(project)
                vault = project / "project-vault"
                _git(vault, "rm", "-q", ".vault-schema")
                _git(vault, "commit", "-q", "-m", "claude(boot): simulate a v1 vault")
                for folder in ("events", "views"):
                    shutil.rmtree(vault / folder, ignore_errors=True)
                _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
                info = ctl.ensure(project)
                if "deferred" not in info.get("migration", "") or (vault / ".vault-schema").exists():
                    errors.append(f"migration must defer while the vault has user edits: {info}")
                _git(vault, "commit", "-q", "-am", "user: edit")
                before = len(_git(vault, "log", "--format=%h").stdout.split())
                info = ctl.ensure(project)
                subjects = _git(vault, "log", "--format=%s").stdout.splitlines()
                if info.get("migrated") != "schema 3" or subjects[0] != "claude(migrate): vault schema 3" \
                        or len(subjects) != before + 1 or _git(vault, "status", "--porcelain").stdout.strip():
                    errors.append(f"git migration commit wrong: {info} {subjects[:2]}")
                ctl.ensure(project)
                if len(_git(vault, "log", "--format=%h").stdout.split()) != before + 1:
                    errors.append("git migration is not idempotent")
                created = _run_vault_cli(script, project, "new", "--kind", "task", "-m", "Git task")
                _run_vault_cli(script, project, "log-event", "--entity", "T-0001", "--type", "started", "--actor", "claude",
                               "-m", "go")
                if created.returncode or _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(event): T-0001 started" \
                        or _git(vault, "status", "--porcelain").stdout.strip():
                    errors.append("git `new`/`log-event` must each leave the vault committed")
                if len((vault / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()) != 2:
                    errors.append("git-mode events were not appended once per operation")

        # Guard grammar: new subcommands and flags pass; metacharacters stay rejected.
        hook = load_hook("vault_guard")
        with temp_workspace() as project:
            (project / "project-vault").mkdir()
            ctl_cmd = "py -3 .claude/hooks/vault_ctl.py "

            def allowed(command: str) -> bool:
                payload_ = vault_hook_payload("Bash", {"command": ctl_cmd + command}, project)
                return hook.evaluate_vault_call(payload_, project)[0]

            for command in ("queue", "queue --write-view",
                            "log-event --entity T-0001 --type started --actor claude --from planned --to in-progress "
                            "-m \"started T-0001\"",
                            "new --kind task --parent I-0001 --depends-on T-0001,T-0002 --priority high --milestone v2.0 "
                            "--write-scope src/a,docs --status queued -m \"Do x\"",
                            "new --kind task -m \"x\" --depends-on T-1 --write-scope a,b",
                            "new -m \"x\" --kind task --priority high",
                            "new --kind task -m \"a.b,c:d(e)/f#g+h=i@j_k-l'm\""):
                if not allowed(command):
                    errors.append(f"vault guard blocked a v2 command: {command!r}")
            for command in ("queue --write-view; rm -rf src", "queue $(whoami)", "queue | cat", "queue --project C:/x",
                            "new --kind task --write-scope src/a;rm -m \"x\"", "new --kind task --write-scope src/a$(x) -m \"x\"",
                            "log-event --entity T-0001 --type x --actor user -m \"x $(whoami)\"",
                            "log-event --entity T-0001 --type x --actor user -m \"x `whoami`\"",
                            "queue --write-view > out.txt", "queue && echo x", "unknown-subcommand",
                            "new --kind task -m \"x $(id)\" --depends-on T-1", "new --kind task -m \"x`id`\" --priority high",
                            "new --kind task -m \"x\\\\y\" --priority high", "new --kind task -m \"x\"y --priority high",
                            "new --kind task -m \"x\" -m \"y\"", "new -m \"x\" --pr C:/x", "new -m \"x\" --project C:/x",
                            "new -m \"x\"; id --kind task", "new -m \"x\" | cat --kind task", "-m \"x\"",
                            "-m \"x\" unknown-subcommand", "new --kind task --pr x -m \"x\"", "status --p x",
                            "new -m \"x\" > out.txt --kind task",
                            "new --kind task -m a", "new --kind task -m 'x y'", "new --kind task -m \"\"",
                            "new --kind task -m \"" + "a" * 201 + "\"", "new --kind task -m \"xé\"",
                            "new --kind task -m \"x\ty\"", "new --kind task -m \"x\x01y\"") + tuple(
                                f"new --kind task -m \"x{ch}y\"" for ch in ";&|<>%^$`\\\"!*?[]{}~"):
                if allowed(command):
                    errors.append(f"vault guard allowed a disallowed v2 command: {command!r}")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


SUGGEST_FAKE_KEY = "FAKEKEY_xyz_0123456789"
SUGGEST_NOTE_PHRASE = "NOTEBODY_UNIQUE_PHRASE_8841"
SUGGEST_KEY_VARS = ("claude_code_gemini", "CLAUDE_CODE_GEMINI", "claude_code_groq", "CLAUDE_CODE_GROQ")
_SUGGEST_MODEL_JSON = json.dumps({"type": "task", "priority": "high", "tags": ["login"], "summary": "MockSummary",
                                  "title": "MockTitle"})


class _MockProvider:
    """Loopback stand-in for one cloud provider: counts requests, records the key headers, answers every task."""

    def __init__(self, shape: str) -> None:
        self.hits = 0
        self.auth_headers: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits += 1
                outer.auth_headers.append(self.headers.get("x-goog-api-key") or self.headers.get("Authorization") or "")
                if shape == "gemini":
                    body = {"candidates": [{"content": {"parts": [{"text": _SUGGEST_MODEL_JSON}]}}]}
                else:
                    body = {"choices": [{"message": {"content": _SUGGEST_MODEL_JSON}}]}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _suggest_env(test_dir: Path, gemini: _MockProvider, groq: _MockProvider, keys: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    for name in SUGGEST_KEY_VARS + ("CLAUDE_VAULT_DISABLE", "CLAUDE_PROJECT_DIR", "CLAUDE_CLOUD_DISABLE"):
        env.pop(name, None)
    env.update({"CLAUDE_CLOUD_TEST": "1", "CLAUDE_CLOUD_TEST_DIR": str(test_dir),
                "CLAUDE_CLOUD_TEST_GEMINI_URL": gemini.url, "CLAUDE_CLOUD_TEST_GROQ_URL": groq.url,
                "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(keys)
    return env


def _run_suggest(project: Path, env: dict[str, str], *args: str, command: str = "suggest") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", str(ROOT / "hooks" / "vault_ctl.py"), "--project", str(project),
                           command, *args], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env,
                          stdin=subprocess.DEVNULL)


def _suggest_json(proc: subprocess.CompletedProcess, label: str) -> dict:
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0:
        errors.append(f"{label}: suggest must exit 0, got {proc.returncode} ({proc.stderr.strip()[:120]})")
    if len(lines) != 1:
        errors.append(f"{label}: suggest must print exactly one JSON line, got {len(lines)}")
        return {}
    try:
        return json.loads(lines[0])
    except ValueError:
        errors.append(f"{label}: suggest output is not JSON")
        return {}


def _suggest_events(project: Path) -> list[dict]:
    path = project / "project-vault" / "events" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _files_under(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()] if root.exists() else []


def check_vault_suggest() -> None:
    hook = load_hook("vault_guard")
    ctl_module = load_hook("vault_ctl")
    with temp_workspace() as project:
        (project / "project-vault").mkdir()

        def verdict(command: str) -> bool:
            return hook.evaluate_vault_call(vault_hook_payload("Bash", {"command": command}, project), project)[0]

        base = "py -3 .claude/hooks/vault_ctl.py"
        for tail in ("T-0001", "T-0001 --task title", "T-0001 --task all", "I-0012 --task classify",
                     "T-0001-fix-login --task summarize"):
            if not verdict(f"{base} suggest {tail}"):
                errors.append(f"vault guard blocked `suggest {tail}`")
        for tail in ("", "T-1", "T-0001 --task bogus", "T-0001 --task title extra", "T-0001 extra",
                     "T-0001 --task=title", "--task title T-0001", "T-0001 --task title --task all",
                     "T-0001 --task title; rm -rf x", "T-0001 && echo x", "T-0001 | cat", "T-0001 $(whoami)",
                     "T-0001 `whoami`", "T-0001 > out", "../T-0001", "..\\T-0001", "T-0001 --project x",
                     "T-0001 --pro x", "T-0001 -m \"x\"", "T-0001 --task title -m \"x\"", "T-0001/../../x",
                     ".claude/x"):
            if verdict(f"{base} suggest {tail}"):
                errors.append(f"vault guard allowed `suggest {tail}`")
        if verdict("py -3 other.py suggest T-0001"):
            errors.append("vault guard allowed suggest through another script")
        if not verdict(f"{base} status"):
            errors.append("vault guard no longer allows `status`")

    gemini, groq = _MockProvider("gemini"), _MockProvider("groq")
    try:
        def setup(with_note: bool = True) -> tuple[Path, Path]:
            project = Path(tempfile.mkdtemp(prefix="vault-suggest-")).resolve()
            test_dir = Path(tempfile.mkdtemp(prefix="vault-suggest-cloud-")).resolve()
            (project / "project-vault").mkdir()
            if with_note:
                body = _note("T-0001", "Fix login", "new").replace("## Problem\n", f"## Problem\n{SUGGEST_NOTE_PHRASE}\n")
                _write_note(project / "project-vault" / "tasks" / "T-0001-fix-login.md", body)
            return project, test_dir

        def leak_scan(label: str, project: Path, test_dir: Path, proc: subprocess.CompletedProcess) -> None:
            texts = {"stdout": proc.stdout, "stderr": proc.stderr}
            events_dir = project / "project-vault" / "events"
            for path in _files_under(events_dir) + _files_under(test_dir / ".cloud"):
                texts[path.name] = path.read_text(encoding="utf-8", errors="replace")
            for where, text in texts.items():
                if SUGGEST_FAKE_KEY in text:
                    errors.append(f"{label}: API key leaked into {where}")
            for path in _files_under(events_dir):
                text = path.read_text(encoding="utf-8")
                if any(word in text for word in (SUGGEST_NOTE_PHRASE, "MockSummary", "MockTitle")):
                    errors.append(f"{label}: event contains note content or suggestion text")

        # Gemini key only: every task is answered by gemini; one event is logged.
        project, test_dir = setup()
        try:
            env = _suggest_env(test_dir, gemini, groq, {"CLAUDE_CODE_GEMINI": SUGGEST_FAKE_KEY})
            note_file = project / "project-vault" / "tasks" / "T-0001-fix-login.md"
            note_before = note_file.read_bytes()
            proc = _run_suggest(project, env, "T-0001")
            data = _suggest_json(proc, "suggest all")
            results = data.get("results", {})
            if data.get("id") != "T-0001" or data.get("ok") is not True or sorted(results) != ["classify", "summarize", "title"]:
                errors.append(f"suggest all returned an unexpected shape: {proc.stdout[:200]!r}")
            for task, entry in results.items():
                if not (entry.get("ok") is True and entry.get("provider") == "gemini" and entry.get("code") == "ok"
                        and entry.get("cached") is False and isinstance(entry.get("result"), dict)
                        and set(entry) == {"ok", "provider", "code", "cached", "result"}):
                    errors.append(f"suggest result for {task} is wrong: {entry}")
            if results.get("title", {}).get("result") != {"title": "MockTitle"}:
                errors.append("suggest title result did not carry the mock title")
            if gemini.hits != 3 or groq.hits != 0:
                errors.append(f"expected 3 gemini and 0 groq requests, saw {gemini.hits}/{groq.hits}")
            if any(SUGGEST_FAKE_KEY not in header for header in gemini.auth_headers):
                errors.append("the provider key was not sent in the request header")
            events = _suggest_events(project)
            if len(events) != 1 or events[0].get("type") != "cloud.suggest" or events[0].get("entity") != "T-0001":
                errors.append(f"suggest must append exactly one cloud.suggest event, got {events}")
            elif "gemini" not in events[0].get("summary", "") or "classify:ok" not in events[0]["summary"]:
                errors.append(f"cloud.suggest summary lacks providers/ok flags: {events[0].get('summary')!r}")
            leak_scan("suggest all", project, test_dir, proc)
            if note_file.read_bytes() != note_before:
                errors.append("suggest modified the note")

            hits_before = gemini.hits
            rerun = _suggest_json(_run_suggest(project, env, "T-0001-fix-login", "--task", "title"), "suggest rerun")
            if rerun.get("results", {}).get("title", {}).get("cached") is not True or gemini.hits != hits_before:
                errors.append("a repeated suggest should be served from the cache without a request")
            if len(_suggest_events(project)) != 2:
                errors.append("each suggest that took the cloud path should log one event")

            # Hooks must never reach the network.
            hits_before = gemini.hits + groq.hits
            for hook_name in ("session-start", "prompt-check"):
                _run_suggest(project, env, command=hook_name)
            if gemini.hits + groq.hits != hits_before:
                errors.append("session-start/prompt-check made a cloud request")
            body = "".join(inspect.getsource(getattr(ctl_module, name))
                           for name in ("build_session_start", "build_prompt_check", "_run_hook"))
            if "suggest" in body or "cloud_infer" in body:
                errors.append("session-start/prompt-check code references suggest or cloud_infer")
        finally:
            _force_rmtree(project)
            _force_rmtree(test_dir)

        # Groq key only.
        project, test_dir = setup()
        try:
            env = _suggest_env(test_dir, gemini, groq, {"CLAUDE_CODE_GROQ": SUGGEST_FAKE_KEY})
            groq_before = groq.hits
            proc = _run_suggest(project, env, "T-0001", "--task", "classify")
            entry = _suggest_json(proc, "suggest groq").get("results", {}).get("classify", {})
            if entry.get("provider") != "groq" or entry.get("ok") is not True or groq.hits != groq_before + 1:
                errors.append(f"groq-only suggest failed: {entry}")
            leak_scan("suggest groq", project, test_dir, proc)
        finally:
            _force_rmtree(project)
            _force_rmtree(test_dir)

        # No key, and hard-disabled with keys present: ok:false, exit 0, zero requests, zero events (no network
        # call happened, so there is nothing to audit and an unconfigured kit leaves the vault untouched).
        both_keys = {"CLAUDE_CODE_GEMINI": SUGGEST_FAKE_KEY, "CLAUDE_CODE_GROQ": SUGGEST_FAKE_KEY}
        for label, keys, extra in (("no key", {}, {}), ("disabled", both_keys, {"CLAUDE_CLOUD_DISABLE": "1"})):
            project, test_dir = setup()
            hits_before = gemini.hits + groq.hits
            try:
                env = _suggest_env(test_dir, gemini, groq, keys)
                env.update(extra)
                proc = _run_suggest(project, env, "T-0001")
                data = _suggest_json(proc, f"suggest {label}")
                codes = {entry.get("code") for entry in data.get("results", {}).values()}
                if data.get("ok") is not False or len(data.get("results", {})) != 3 or codes - {"no_key", "disabled"}:
                    errors.append(f"suggest ({label}) should return ok:false entries, got {proc.stdout[:200]!r}")
                if gemini.hits + groq.hits != hits_before:
                    errors.append(f"suggest ({label}) made a request")
                if _suggest_events(project):
                    errors.append(f"suggest ({label}) made no network call and must log no event")
                leak_scan(f"suggest {label}", project, test_dir, proc)
            finally:
                _force_rmtree(project)
                _force_rmtree(test_dir)

        # Missing note, bad task, bad id, linked folder: exit 0, ok:false, no network, no event.
        project, test_dir = setup()
        outside = Path(tempfile.mkdtemp(prefix="vault-suggest-out-")).resolve()
        hits_before = gemini.hits + groq.hits
        try:
            env = _suggest_env(test_dir, gemini, groq, {"CLAUDE_CODE_GEMINI": SUGGEST_FAKE_KEY})
            for label, args, code in (("missing note", ("T-0099",), "no_note"),
                                      ("bad task", ("T-0001", "--task", "bogus"), "bad_task"),
                                      ("bad id", ("..T-0001",), "bad_id")):
                data = _suggest_json(_run_suggest(project, env, *args), f"suggest {label}")
                if data.get("ok") is not False or data.get("code") != code:
                    errors.append(f"suggest ({label}) should report {code}, got {data}")
            _write_note(outside / "T-0009-escape.md", _note("T-0009", "Escape", "new"))
            if _make_dir_link(project / "project-vault" / "issues", outside):
                data = _suggest_json(_run_suggest(project, env, "T-0009"), "suggest linked folder")
                if data.get("ok") is not False or data.get("code") != "no_note":
                    errors.append(f"a note behind a linked folder must not be read, got {data}")
            if gemini.hits + groq.hits != hits_before or _suggest_events(project):
                errors.append("failed suggest lookups must not call the network or log events")
        finally:
            _force_rmtree(project)
            _force_rmtree(test_dir)
            _force_rmtree(outside)

        # Vault missing: exit 0, ok:false, nothing created.
        project, test_dir = setup(with_note=False)
        try:
            _force_rmtree(project / "project-vault")
            env = _suggest_env(test_dir, gemini, groq, {"CLAUDE_CODE_GEMINI": SUGGEST_FAKE_KEY})
            data = _suggest_json(_run_suggest(project, env, "T-0001"), "suggest missing vault")
            if data.get("ok") is not False or (project / "project-vault").exists():
                errors.append(f"suggest without a vault should report ok:false and create nothing, got {data}")
        finally:
            _force_rmtree(project)
            _force_rmtree(test_dir)
    finally:
        gemini.close()
        groq.close()


def check_budget_contract() -> None:
    budgets = {"TRIVIAL": 4, "SMALL": 6, "MODERATE": 12, "COMPLEX": 24}
    rule = (RULES / "18-task-sizing-and-delegation.md").read_text(encoding="utf-8")
    for task_class, total in budgets.items():
        if not re.search(rf"\| {task_class} \|.*\| {total} \|", rule):
            errors.append(f"budget table missing {task_class}={total}")
    for phrase in ["deterministic runtime guard", "prompt_id", "parallel Agent calls", "budget_after"]:
        if phrase not in rule:
            errors.append(f"budget rule missing {phrase}")

def check_mcp_and_docs() -> None:
    # 1.9.0: Context7 is scoped to research-lead alone; no agent ships Playwright by default.
    for path in sorted(AGENTS.glob("*.md")):
        name = load_frontmatter(path).get("name", path.stem)
        data = agent(name)
        servers = json.dumps(data.get("mcpServers", []), sort_keys=True).lower()
        if name == "research-lead":
            if "context7" not in servers:
                errors.append("research-lead missing Context7")
            if "toolsearch" not in str(data.get("tools", "")).lower():
                errors.append("research-lead missing ToolSearch (needed to load deferred Context7 tools)")
        else:
            if "context7" in servers:
                errors.append(f"{name} must not receive Context7 (research-lead only)")
            if "toolsearch" in str(data.get("tools", "")).lower():
                errors.append(f"{name} must not carry ToolSearch (research-lead only)")
        if "playwright" in servers:
            errors.append(f"{name} must not ship Playwright MCP by default (opt-in per docs/MCP.md)")
    mcp_doc = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
    for needle in ("@playwright/mcp@1", "--headless", "--isolated", "--idle-timeout=300000", "mcpServers", ".mcp.json"):
        if needle not in mcp_doc:
            errors.append(f"docs/MCP.md opt-in Playwright recipe missing {needle!r}")
    if "Context7" not in mcp_doc or "research-lead" not in mcp_doc:
        errors.append("docs/MCP.md does not document Context7 scoped to research-lead")
    removed_rules = ["100-reliability-security", "150-git", "26-investigation-and-audit", "28-project-vault", "45-playbooks"]
    for stem in removed_rules:
        if (RULES / f"{stem}.md").exists():
            errors.append(f"rules/{stem}.md was retired in 1.9.0 but is still shipped")
    if (ROOT / "VERSION").read_text(encoding="utf-8").strip() != "1.10.0":
        errors.append("VERSION is not 1.10.0")
    handoff = ROOT / "skills" / "session-handoff" / "SKILL.md"
    if not handoff.is_file():
        errors.append("skills/session-handoff/SKILL.md is missing")
    elif "session-handoff" not in (AGENTS / "orchestrator.md").read_text(encoding="utf-8"):
        errors.append("orchestrator does not point to the session-handoff skill")

def check_docs() -> None:
    docs = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.md"))
    if "1.10.0" not in docs:
        errors.append("docs do not mention 1.10.0")
    if "vault_ctl.py" not in docs or "CLAUDE_VAULT_DISABLE" not in docs:
        errors.append("docs do not describe the project vault controller and its disable switch")
    if "deterministic" not in docs.lower() or "agent_guard.py" not in docs:
        errors.append("docs do not describe deterministic Agent guard")
    if "py -3" not in (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8"):
        errors.append("INSTALL.md does not document the `py -3` hook launcher")
    if "existing `.claude`" not in docs:
        errors.append("install docs do not describe safe handling of an existing .claude tree")
    readme = (ROOT / "evals" / "README.md").read_text(encoding="utf-8")
    if "Context7 appears" not in readme:
        errors.append("eval README lost its Context7 routing scenario")
    elif re.search(r"Context7 appears only on research/planning|Playwright appears only\s+on testing", readme):
        errors.append("eval README MCP routing scenario is stale: Context7 is research-lead only and Playwright is opt-in since 1.9.0")

def main() -> int:
    try:
        settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"settings.json parse failed: {exc}")
        settings = {}
    checks = [
        ("declared graph", check_declared_graph),
        ("capability boundaries", check_capability_boundaries),
        ("watchdog wiring", lambda: check_watchdogs(settings)),
        ("deterministic runtime guard", check_runtime_guard),
        ("deterministic stop guard", check_stop_guard),
        ("budget contract", check_budget_contract),
        ("MCP scope", check_mcp_and_docs),
        ("documentation", check_docs),
        ("vault agent guard", check_vault_guard),
        ("vault tool guard", check_vault_hook),
        ("vault notes", check_vault_notes),
        ("vault controller", check_vault_ctl),
        ("vault guard scope", check_vault_guard_scope),
        ("vault exclude", check_vault_exclude),
        ("vault plain manifest", check_vault_plain_manifest),
        ("vault new and lock", check_vault_new_and_lock),
        ("vault v2", check_vault_v2),
        ("vault suggest", check_vault_suggest),
    ]
    for label, fn in checks:
        before = len(errors)
        status = None
        try:
            fn()
        except Inconclusive as exc:
            inconclusive.append(f"{label}: {exc}")
            status = "INCONCLUSIVE"
        except Exception as exc:
            errors.append(f"{label}: checker raised {type(exc).__name__}: {exc}")
        if status is None:
            status = "PASS" if len(errors) == before else "FAIL"
        print(f"{status}  {label}")
    if errors:
        print("\nFAIL")
        for error in errors:
            print(" -", error)
        return 1
    if inconclusive:
        print("\nINCONCLUSIVE")
        for reason in inconclusive:
            print(" -", reason)
        return 2
    print("\nPASS")
    print("Deterministic control-plane contract suite: all checks passed")
    print("Live Claude Code trace behavior remains environment-dependent")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
