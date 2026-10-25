#!/usr/bin/env python3
"""Deterministic control-plane checks for the Claude orchestration package.

This suite validates the package declarations and directly exercises the deterministic
Agent guard with representative allowed/blocked calls. It does not claim to be a live
Claude Code integration test; live trace verification remains environment-dependent.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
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
    if "sole permitted tool" not in orch_text or "repository files or inspect project contents" not in orch_text:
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
    prompt_count = 0
    for group, entries in hooks.items():
        for entry in entries:
            for hook in entry.get("hooks", []):
                if hook.get("type") == "prompt":
                    prompt_count += 1
                    if hook.get("model") != "claude-haiku-5-5":
                        errors.append(f"{group} prompt watchdog model drifted from claude-haiku-5-5")
                    if "$ARGUMENTS" not in hook.get("prompt", ""):
                        errors.append(f"{group} prompt watchdog does not inspect $ARGUMENTS")
    if prompt_count != 3:
        errors.append(f"expected three semantic prompt watchdogs, got {prompt_count}")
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
    # Cap of 8 per prompt.
    state = None
    for i in range(guard.VAULT_CALL_CAP):
        ok, _, state = guard.evaluate_agent_call(vault_agent_payload("orchestrator", "VAULT OP: update"), state)
        if not ok:
            errors.append(f"agent guard rejected vault-keeper call {i + 1} of {guard.VAULT_CALL_CAP}")
            break
    else:
        ok, _, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", "VAULT OP: update"), state)
        if ok:
            errors.append("agent guard failed to block the 9th vault-keeper call")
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
            "py -3 .claude/hooks/vault_ctl.py commit --actor claude -m \"claude(start): T-0007 Fix login & more\"",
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
        capture_output=True, text=True, encoding="utf-8", timeout=60,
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
            if sorted(_git(vault, "ls-files").stdout.split()) != [".gitignore", "Inbox.md", "Overview.md"]:
                errors.append("vault seed files are not exactly .gitignore, Inbox.md, Overview.md")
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
    context_agents = {"research-lead", "planning-lead", "implementation-lead", "audit-lead"}
    for name in context_agents:
        servers = json.dumps(agent(name).get("mcpServers", []), sort_keys=True).lower()
        if "context7" not in servers:
            errors.append(f"{name} missing Context7")
        if "@playwright/mcp@" in servers:
            errors.append(f"{name} must not receive Playwright MCP")
    for name in ["testing-lead", "test-runner"]:
        servers = json.dumps(agent(name).get("mcpServers", []), sort_keys=True)
        if "playwright" not in servers or "@playwright/mcp@1" not in servers:
            errors.append(f"{name} missing approved Playwright MCP")
        for flag in ["--headless", "--isolated", "--idle-timeout=300000"]:
            if flag not in servers:
                errors.append(f"{name} missing Playwright flag {flag}")

def check_docs() -> None:
    docs = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.md"))
    if "1.5.0" not in docs:
        errors.append("docs do not mention 1.5.0")
    if "vault_ctl.py" not in docs or "CLAUDE_VAULT_DISABLE" not in docs:
        errors.append("docs do not describe the project vault controller and its disable switch")
    if "deterministic" not in docs.lower() or "agent_guard.py" not in docs:
        errors.append("docs do not describe deterministic Agent guard")
    if "py -3" not in (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8"):
        errors.append("INSTALL.md does not document the `py -3` hook launcher")
    if "existing `.claude`" not in docs:
        errors.append("install docs do not describe safe handling of an existing .claude tree")
    if "Context7 appears" not in (ROOT / "evals" / "README.md").read_text(encoding="utf-8"):
        errors.append("eval README has stale Context7 routing scenario")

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
