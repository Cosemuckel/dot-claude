#!/usr/bin/env python3
"""Deterministic control-plane checks for the Claude orchestration package.

This suite validates the package declarations and directly exercises the deterministic
Agent guard with representative allowed/blocked calls. It does not claim to be a live
Claude Code integration test; live trace verification remains environment-dependent.
"""
from __future__ import annotations

import contextlib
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
    # Schema 4 ops: sync|roadmap|plan|wave|finish|update, each optionally followed by one milestone id.
    for op in ("sync", "update", "finish", "roadmap", "plan", "wave",
               "wave M3", "finish M3", "plan M12", "roadmap M1", "update M7", "sync M2"):
        ok, reason, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", f"VAULT OP: {op}"), None)
        if not ok:
            errors.append(f"agent guard rejected VAULT OP: {op}: {reason}")
    for bad_op in ("begin", "begin M3", "wave M0", "wave M03", "wave M", "wave m3", "wave M3 M4", "wave M3x",
                   "finish T-0001", "suggest", "queue", "tracker"):
        ok, _, _ = guard.evaluate_agent_call(vault_agent_payload("orchestrator", f"VAULT OP: {bad_op}"), None)
        if ok:
            errors.append(f"agent guard accepted the retired/malformed VAULT OP: {bad_op}")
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
    missing_subcommands = {"status", "diff", "commit", "open", "log", "new-m", "dissect", "m-set", "wp-check", "wp-ready",
                           "wp-set", "roadmap", "finish"} - set(hook.SUBCOMMANDS)
    if missing_subcommands:
        errors.append(f"vault_guard SUBCOMMANDS lacks the milestone commands: {sorted(missing_subcommands)}")
    retired_subcommands = {"suggest", "queue", "tracker", "next-id", "log-event", "new"} & set(hook.SUBCOMMANDS)
    if retired_subcommands:
        errors.append(f"vault_guard SUBCOMMANDS still allows retired commands: {sorted(retired_subcommands)}")
    with temp_workspace() as project:
        (project / "project-vault").mkdir()
        (project / "src").mkdir()

        def verdict(tool, tool_input, agent="vault-keeper"):
            return hook.evaluate_vault_call(vault_hook_payload(tool, tool_input, project, agent), project)[0]

        inside = str(project / "project-vault" / "milestones" / "M1-x.md")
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
            "py -3 .claude/hooks/vault_ctl.py commit --actor claude -m \"claude(start): M7 Fix login (it's #2)\"",
            "py -3 .claude/hooks/vault_ctl.py new-m -m \"Ship login\" --mtype build --series normal --depends-on M1,M2",
            "py -3 .claude/hooks/vault_ctl.py dissect M3",
            "py -3 .claude/hooks/vault_ctl.py m-set M3 --status in-progress",
            "py -3 .claude/hooks/vault_ctl.py wp-check M3 --write",
            "py -3 .claude/hooks/vault_ctl.py wp-ready M3",
            "py -3 .claude/hooks/vault_ctl.py wp-set M3.WP1,M3.WP2 --status blocked",
            "py -3 .claude/hooks/vault_ctl.py roadmap --write",
            "py -3 .claude/hooks/vault_ctl.py finish M3 --status done",
        ]
        for command in allowed_bash:
            if not verdict("Bash", {"command": command}):
                errors.append(f"vault guard blocked a legitimate vault_ctl command: {command!r}")
        blocked_bash = [
            "git status",
            "git -C project-vault reset --hard",
            "py -3 .claude/hooks/vault_ctl.py suggest T-0001",
            "py -3 .claude/hooks/vault_ctl.py queue",
            "py -3 .claude/hooks/vault_ctl.py tracker",
            "py -3 .claude/hooks/vault_ctl.py next-id task",
            "py -3 .claude/hooks/vault_ctl.py log-event x",
            "py -3 .claude/hooks/vault_ctl.py new --kind task -m \"x\"",
            "py -3 .claude/hooks/vault_ctl.py new-m -m \"x\" --project C:/elsewhere",
            "py -3 .claude/hooks/vault_ctl.py new-m -m \"x\"; rm -rf src",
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
    """A schema 1-3 task or issue note; only used as a legacy fixture for the schema 4 migration."""
    kind = "issue" if note_id.startswith("I") else "task"
    return (f"---\ntype: {kind}\nid: {note_id}\ntitle: {title}\nstatus: {status}\nparents: {parents}\n"
            "related: []\ncreated: 2026-10-25T10:00\nsource: claude\n---\n## Problem\n## Log\n")


def _seed_plain_vault(ctl, project: Path) -> Path:
    """A freshly seeded schema 4 vault without git: seed files plus a synced manifest."""
    vault = project / "project-vault"
    ctl._write_seed_files(vault)
    ctl._write_manifest(vault)
    return vault


def _roadmap_rows(ctl, vault: Path) -> dict[str, dict]:
    return {m["id"]: m for m in ctl._load_roadmap(vault).milestones()}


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
        ctl._write_seed_files(vault)
        _write_note(vault / "Inbox.md", "# Inbox\n\n## user-new\n- fix the thing\n- ? unclear\n\n## processed\n- -> [[M1]]\n")
        ctl._write_manifest(vault)
        made = [ctl.create_milestone(project, "Login", "normal", "build", []),
                ctl.create_milestone(project, "Logout", "normal", "build", ["M1"]),
                ctl.create_milestone(project, "Reports", "normal", "build", ["M1"]),
                ctl.create_milestone(project, "Audit", "normal", "audit", []),
                ctl.create_milestone(project, "Hotfix", "fix", "fix", [])]
        if [m["id"] for m in made] != ["M1", "M2", "M3", "M4", "M1000"]:
            errors.append(f"milestone ids not allocated per series: {[m['id'] for m in made]}")
        ctl.set_milestone_status(project, "M1", "in-progress")
        ctl.set_milestone_status(project, "M3", "blocked")
        ctl.finish_milestone(project, "M4", "dropped")
        rows = _roadmap_rows(ctl, vault)
        if rows["M2"]["depends_on"] != ["M1"] or rows["M1000"]["mtype"] != "fix" or rows["M4"]["status"] != "dropped":
            errors.append("roadmap rows lost dependencies, mtype, or the dropped status")
        summary = ctl.open_items(project)
        if [(item["id"], item["status"]) for item in summary["active"]] != [("M1", "in-progress"), ("M3", "blocked")]:
            errors.append(f"vault active milestones wrong: {summary['active']}")
        if (summary["next_milestone"] or {}).get("id") != "M1":
            errors.append(f"an in-progress milestone must be resumed first: {summary['next_milestone']}")
        if summary["inbox_unprocessed"] != 1:
            errors.append(f"vault inbox count should ignore '?' bullets and processed items, got {summary['inbox_unprocessed']}")
        if {"open", "resume"} & set(summary):
            errors.append(f"open_items still reports the retired note-system keys: {sorted(summary)}")

        def row(mid: str, status: str, deps: list, index: int) -> dict:
            return {"id": mid, "status": status, "depends_on": deps, "title": f"{mid} title", "line_index": index}

        pick = ctl.next_milestone([row("M1", "done", [], 0), row("M2", "planned", ["M1"], 1), row("M3", "planned", ["M2"], 2),
                                   row("M4", "blocked", [], 3), row("M5", "planned", ["M1"], 4)])
        if (pick or {}).get("id") != "M2":
            errors.append(f"next milestone should be the lowest planned one with every dependency done, got {pick}")
        if ctl.next_milestone([row("M1", "planned", ["M2"], 0), row("M2", "planned", ["M1"], 1)]) is not None:
            errors.append("a dependency cycle must leave no next milestone")
        meta = ctl.parse_frontmatter('---\ntitle: "Quoted: title"\nparents: ["[[A-1]]", "[[B-2]]"]\n---\nbody')
        if meta.get("title") != "Quoted: title" or ctl._list_field(meta.get("parents", "")) != ["A-1", "B-2"]:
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
            if (vault / ".vault-schema").read_text(encoding="utf-8").strip() != "4":
                errors.append("a fresh vault must be born at schema 4")
            retired_dirs = [name for name in ("tasks", "issues", "milestones", "views") if (vault / name).exists()]
            if retired_dirs:
                errors.append(f"a fresh vault must not hold the retired schema 1-3 folders: {retired_dirs}")
            overview_text = (vault / "Overview.md").read_text(encoding="utf-8")
            if "tracker:" in overview_text or "## Progress" in overview_text:
                errors.append("a fresh Overview.md must be prose only (no tracker region)")
            roadmap_text = (vault / "ROADMAP.md").read_text(encoding="utf-8")
            if ctl.LIST_START not in roadmap_text or ctl.MATRIX_START not in roadmap_text:
                errors.append("a fresh ROADMAP.md must carry the milestone list and matrix markers")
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
            created = ctl.create_milestone(project, "X", "normal", "build", [])
            if created["id"] != "M1" or _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(new-m): M1 X"                     or _git(vault, "status", "--porcelain").stdout.strip():
                errors.append(f"new-m must add M1 and leave the vault committed as claude(new-m): {created}")
            _write_note(vault / "Notes.md", "# notes\n")
            code, _ = ctl.commit(project, "claude", "claude(organize): notes")
            if code != 0 or _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(organize): notes":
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
                    or list(_roadmap_rows(ctl, vault)) != ["M1"]:
                errors.append("reattached vault lost history or the roadmap")

            line = ctl.build_session_start(project)
            if not line.startswith("VAULT: existing | dirty=0 | active=0 | inbox=0")                     or "NEXT-M: M1 planned X" not in line or "M-ACTIVE:" in line or "OPEN:" in line or "open=" in line:
                errors.append(f"session-start summary unexpected: {line!r}")
            ctl.set_milestone_status(project, "M1", "in-progress")
            line = ctl.build_session_start(project)
            if not line.startswith("VAULT: existing | dirty=0 | active=1 | inbox=0")                     or "M-ACTIVE: M1 in-progress X" not in line or "NEXT-M: M1 in-progress X" not in line                     or "OPEN:" in line or "open=" in line:
                errors.append(f"session-start summary with an active milestone unexpected: {line!r}")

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
        vault.mkdir(parents=True)
        (vault / ".git").mkdir()
        (project / "src").mkdir()
        (outside / "secret.md").write_text("x", encoding="utf-8")

        def verdict(tool, tool_input, agent="vault-keeper"):
            return hook.evaluate_vault_call(vault_hook_payload(tool, tool_input, project, agent), project)[0]

        v = str(vault)
        allowed = [
            ("Read", {"file_path": v + "/ROADMAP.md"}),
            ("Read", {"file_path": "project-vault/Inbox.md"}),
            ("Grep", {"pattern": "status", "path": v}),
            ("Grep", {"pattern": "status", "path": "project-vault/events"}),
            ("Glob", {"pattern": "archive/**/*.md", "path": v}),
            ("Glob", {"pattern": "**/*.md", "path": "project-vault"}),
            ("Write", {"file_path": v + "/ROADMAP.md"}),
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
        for command in (f"py -3 {controller} new-m --mtype fix --series fix -m \"Fix login\"",
                        f"py -3 {project.as_posix()}/{controller} status",
                        f"py -3 {controller} commit --actor claude -m \"claude(new-m): M1 Fix\""):
            if not verdict("Bash", {"command": command}):
                errors.append(f"vault guard blocked legitimate command {command!r}")
        for command in (f"py -3 {controller} --pro {outside} status",
                        f"py -3 {controller} --proj {outside} status",
                        f"py -3 {controller} --project={outside} status",
                        f"py -3 {controller} status --pro x",
                        f"py -3 {controller} status --pr x",
                        f"py -3 {controller} new-m -m \"x\" --project x",
                        f"py -3 {controller} new --kind task -m \"x\"",
                        f"py -3 {controller} session-start",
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
            _write_note(vault / "notes" / "a.md", "aaaa")
            if dirty() != ["notes/a.md"]:
                errors.append(f"added file not detected: {dirty()}")
            ctl.commit(project, "user", None)
            if dirty():
                errors.append("commit did not sync the plain vault")
            _write_note(vault / "notes" / "a.md", "bbbb")  # same size, different content
            if dirty() != ["notes/a.md"]:
                errors.append(f"same-size modification not detected: {dirty()}")
            ctl.commit(project, "user", None)
            (vault / "notes" / "a.md").rename(vault / "notes" / "b.md")
            if dirty() != ["notes/a.md", "notes/b.md"]:
                errors.append(f"rename not reported as delete plus add: {dirty()}")
            ctl.commit(project, "user", None)
            (vault / "notes" / "b.md").unlink()
            if dirty() != ["notes/b.md"]:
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

        # 20 concurrent `new-m` processes against a no-git vault: normal and fix series interleaved.
        with temp_workspace() as project:
            vault = _seed_plain_vault(ctl, project)
            env = {k: v for k, v in os.environ.items() if k not in {"CLAUDE_VAULT_DISABLE", "CLAUDE_PROJECT_DIR"}}
            procs = []
            for index in range(20):
                series = ["--series", "fix"] if index % 2 else []
                procs.append(subprocess.Popen(
                    [sys.executable, str(script), "--project", str(project), "new-m", "-m", f"Concurrent {index}", *series],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env))
            ids = []
            for proc in procs:
                out, err = proc.communicate(timeout=180)
                if proc.returncode != 0:
                    errors.append(f"concurrent `new-m` failed: {err.strip()[-200:]}")
                else:
                    ids.append(json.loads(out)["id"])
            expected_ids = [f"M{n}" for n in range(1, 11)] + [f"M{n}" for n in range(1000, 1010)]
            if sorted(ids) != sorted(expected_ids):
                errors.append(f"concurrent `new-m` ids not unique and contiguous per series: {sorted(ids)}")
            roadmap = ctl._load_roadmap(vault)
            rows = roadmap.milestones()
            if sorted(m["id"] for m in rows) != sorted(expected_ids) or ctl._list_problems(roadmap, rows):
                errors.append("concurrent `new-m` lost or corrupted roadmap rows")
            leftovers = [p.name for p in vault.rglob("*") if ".tmp-" in p.name or p.name.startswith(".vault.lock")]
            if leftovers:
                errors.append(f"concurrent `new-m` left temp/lock files: {leftovers}")
            if ctl.status(project)["count"] != 0:
                errors.append("plain vault should be synced after `new-m`")
            # A dirty vault defers: the milestone is written but user edits are never swept into Claude's sync.
            _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
            proc = _run_vault_cli(script, project, "new-m", "-m", "Deferred")
            deferred = json.loads(proc.stdout) if proc.returncode == 0 else {}
            if deferred.get("commit") != "deferred" or "Inbox.md" not in ctl.status(project)["dirty"]:
                errors.append(f"`new-m` must defer while the vault has uncommitted user edits: {proc.stdout!r} {proc.stderr.strip()}")

        if shutil.which("git") is not None:
            with temp_workspace() as project:
                _git(project, "init", "-q")
                (project / "a.txt").write_text("a", encoding="utf-8")
                _git(project, "add", "-A")
                _git(project, "commit", "-q", "-m", "init")
                ctl.ensure(project)
                vault = project / "project-vault"
                first = _run_vault_cli(script, project, "new-m", "-m", "Login broken")
                second = _run_vault_cli(script, project, "new-m", "-m", "Fix login", "--mtype", "audit", "--depends-on", "M1")
                if first.returncode != 0 or second.returncode != 0:
                    errors.append(f"git-mode `new-m` failed: {first.stderr.strip()} {second.stderr.strip()}")
                else:
                    rows = _roadmap_rows(ctl, vault)
                    if list(rows) != ["M1", "M2"] or rows["M2"]["depends_on"] != ["M1"] or rows["M2"]["mtype"] != "audit"                             or rows["M2"]["status"] != "planned":
                        errors.append(f"git-mode `new-m` wrote unexpected roadmap rows: {rows}")
                    if _git(vault, "status", "--porcelain").stdout.strip() or                             _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(new-m): M2 Fix login":
                        errors.append("git-mode `new-m` must leave the vault committed")
                _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
                head = _git(vault, "rev-parse", "HEAD").stdout.strip()
                proc = _run_vault_cli(script, project, "new-m", "-m", "Blocked")
                deferred = json.loads(proc.stdout) if proc.returncode == 0 else {}
                if deferred.get("commit") != "deferred" or _git(vault, "rev-parse", "HEAD").stdout.strip() != head                         or _git(vault, "status", "--porcelain").stdout.split() == []:
                    errors.append("git-mode `new-m` must defer (no commit) while the vault is dirty")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


def check_vault_schema4() -> None:
    ctl = load_hook("vault_ctl")
    script = ROOT / "hooks" / "vault_ctl.py"
    saved = os.environ.pop("CLAUDE_VAULT_DISABLE", None)
    try:
        # A schema 1 vault migrates once to schema 4; task/issue notes, views and events are never touched.
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault, fresh=False)
            legacy_files = {
                "tasks/T-0001-old.md": _note("T-0001", "Old task", "paused", '["[[I-0001-old]]"]'),
                "issues/I-0001-old.md": _note("I-0001", "Old issue", "in-progress"),
                "views/queue.md": "# queue\n",
                "events/events.jsonl": '{"id": "E-000001"}\n',
            }
            for rel, text in legacy_files.items():
                _write_note(vault / rel, text)
            ctl._write_manifest(vault)
            before = {rel: (vault / rel).read_bytes() for rel in legacy_files}
            saved_path = os.environ.get("PATH", "")
            with temp_workspace() as no_git_bin:
                os.environ["PATH"] = str(no_git_bin)  # plain (no-git) vault: manifest-based change detection
                try:
                    info = ctl.ensure(project)
                    again = ctl.ensure(project)
                finally:
                    os.environ["PATH"] = saved_path
            if info.get("migrated") != "schema 4" or (vault / ".vault-schema").read_text(encoding="utf-8").strip() != "4" \
                    or not (vault / "ROADMAP.md").is_file() or ctl.LIST_START not in (vault / "ROADMAP.md").read_text(encoding="utf-8"):
                errors.append(f"schema 1 -> 4 migration did not add the marker and a ROADMAP.md with the milestone list: {info}")
            if any((vault / rel).read_bytes() != data for rel, data in before.items()):
                errors.append("migration altered legacy tasks/issues/views/events files")
            if (vault / "milestones").exists() or _roadmap_rows(ctl, vault):
                errors.append("migrating a vault without schema 3 milestones must not invent milestones")
            if "migrated" in again or ctl.status(project)["count"] != 0:
                errors.append("second ensure re-ran the migration or left the vault dirty")

        # A schema 3 vault folds its milestone files into ROADMAP.md and archives them.
        with temp_workspace() as project:
            vault = project / "project-vault"
            ctl._write_seed_files(vault, fresh=False)
            _write_note(vault / ".vault-schema", "3\n")
            _write_note(vault / "ROADMAP.md", "# Roadmap\n\nUSER_PROSE_A\n\n<!-- roadmap:start -->\nOLDREGION\n<!-- roadmap:end -->\n\nUSER_PROSE_B\n")
            for stem, mid, status, deps in (("M1-login", "M1", "done", "[]"), ("M2-reports", "M2", "planned", '["M1"]')):
                _write_note(vault / "milestones" / f"{stem}.md",
                            f"---\ntype: milestone\nid: {mid}\ntitle: {stem}\nstatus: {status}\nmtype: build\ndepends_on: {deps}\n---\n"
                            "## Scope\nsrc/auth\n\n## Log\n- 2026-10-01T10:00 created\n")
            ctl._write_manifest(vault)
            saved_path = os.environ.get("PATH", "")
            with temp_workspace() as no_git_bin:
                os.environ["PATH"] = str(no_git_bin)
                try:
                    info = ctl.ensure(project)
                finally:
                    os.environ["PATH"] = saved_path
            rows = _roadmap_rows(ctl, vault)
            text = (vault / "ROADMAP.md").read_text(encoding="utf-8") if (vault / "ROADMAP.md").is_file() else ""
            if info.get("migrated") != "schema 4" or (vault / ".vault-schema").read_text(encoding="utf-8").strip() != "4":
                errors.append(f"schema 3 -> 4 migration did not run: {info}")
            if sorted(rows) != ["M1", "M2"] or rows["M1"]["status"] != "done" or rows["M2"]["depends_on"] != ["M1"]:
                errors.append(f"schema 3 milestones were not folded into the roadmap list: {rows}")
            if "USER_PROSE_A" not in text or "USER_PROSE_B" not in text or "OLDREGION" in text:
                errors.append("schema 3 migration must keep user prose and drop only the old generated region")
            archived = vault / "archive" / "schema3" / "milestones"
            if (vault / "milestones").exists() or sorted(path.name for path in archived.glob("*.md")) != ["M1-login.md", "M2-reports.md"]:
                errors.append("schema 3 milestone files were not archived to archive/schema3/milestones/")

        # CLI behavior on a plain schema 4 vault: ids, rows, events, validation, roadmap, retired commands.
        with temp_workspace() as project:
            vault = _seed_plain_vault(ctl, project)
            first = _run_vault_cli(script, project, "new-m", "-m", "Alpha")
            second = _run_vault_cli(script, project, "new-m", "-m", "Beta", "--mtype", "audit", "--depends-on", "M1")
            third = _run_vault_cli(script, project, "new-m", "-m", "Gamma", "--series", "fix", "--depends-on", "M1,M2")
            if first.returncode or second.returncode or third.returncode:
                errors.append(f"`new-m` failed: {first.stderr} {second.stderr} {third.stderr}")
                return
            rows = _roadmap_rows(ctl, vault)
            if list(rows) != ["M1", "M2", "M1000"] or rows["M2"]["mtype"] != "audit" or rows["M1000"]["mtype"] != "fix" \
                    or rows["M1000"]["depends_on"] != ["M1", "M2"] or {m["status"] for m in rows.values()} != {"planned"}:
                errors.append(f"`new-m` wrote unexpected roadmap rows: {rows}")
            for bad in (("--depends-on", "M99"), ("--depends-on", "T-0001"), ("--mtype", "fix"), ("--mtype", "bogus"),
                        ("--series", "fix", "--mtype", "build"), ("--series", "bogus"),
                        ("--parent", "I-0001"), ("--priority", "high"), ("--write-scope", "src"), ("--milestone", "v2")):
                if _run_vault_cli(script, project, "new-m", "-m", "Bad", *bad).returncode == 0:
                    errors.append(f"`new-m` accepted invalid {bad}")
            if _run_vault_cli(script, project, "new-m", "-m", "").returncode == 0:
                errors.append("`new-m` accepted an empty title")
            if list(_roadmap_rows(ctl, vault)) != ["M1", "M2", "M1000"]:
                errors.append("a rejected `new-m` still changed the roadmap")
            events_path = vault / "events" / "events.jsonl"
            events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()] if events_path.exists() else []
            keys = {"id", "ts", "entity", "type", "actor", "from", "to", "summary"}
            if [e["id"] for e in events] != ["E-000001", "E-000002", "E-000003"] or any(set(e) != keys for e in events) or \
                    [(e["entity"], e["type"]) for e in events] != [("M1", "created"), ("M2", "created"), ("M1000", "created")]:
                errors.append(f"events were not appended exactly once per `new-m`: {events}")
            if ctl.status(project)["count"] != 0:
                errors.append("`new-m` should leave a clean plain vault synced")

            report = _run_vault_cli(script, project, "roadmap")
            data = json.loads(report.stdout) if report.returncode == 0 else {}
            if [m["id"] for m in data.get("milestones", [])] != ["M1", "M2", "M1000"] or data.get("problems") != [] \
                    or (data.get("next") or {}).get("id") != "M1":
                errors.append(f"`roadmap` report unexpected: {report.stdout!r} {report.stderr.strip()}")
            text = (vault / "ROADMAP.md").read_text(encoding="utf-8")
            _write_note(vault / "ROADMAP.md", text.replace("# Roadmap\n", "# Roadmap\n\nUSER_NOTE_7731\n", 1))
            ctl._write_manifest(vault)
            written = _run_vault_cli(script, project, "roadmap", "--write")
            again = _run_vault_cli(script, project, "roadmap", "--write")
            wdata = json.loads(written.stdout) if written.returncode == 0 else {}
            adata = json.loads(again.stdout) if again.returncode == 0 else {}
            if wdata.get("commit") != "no-git-synced" or "USER_NOTE_7731" not in (vault / "ROADMAP.md").read_text(encoding="utf-8"):
                errors.append(f"`roadmap --write` must sync a clean plain vault and keep user text: {written.stdout!r} {written.stderr.strip()}")
            if adata.get("written") is not False:
                errors.append(f"`roadmap --write` is not idempotent: {again.stdout!r}")

            moved = _run_vault_cli(script, project, "m-set", "M1", "--status", "in-progress")
            if moved.returncode or _roadmap_rows(ctl, vault)["M1"]["status"] != "in-progress":
                errors.append(f"`m-set` failed: {moved.stderr.strip()}")
            for argv in (("m-set", "M1", "--status", "done"), ("m-set", "M99", "--status", "blocked"),
                         ("finish", "M2"), ("finish", "M99", "--status", "dropped"), ("dissect", "M99"),
                         ("wp-set", "M1.WP1", "--status", "done"), ("wp-ready", "M99")):
                if _run_vault_cli(script, project, *argv).returncode == 0:
                    errors.append(f"`{' '.join(argv)}` should have failed")
            dropped = _run_vault_cli(script, project, "finish", "M1", "--status", "dropped")
            if dropped.returncode or _roadmap_rows(ctl, vault)["M1"]["status"] != "dropped":
                errors.append(f"`finish --status dropped` failed: {dropped.stderr.strip()}")
            if _run_vault_cli(script, project, "finish", "M1", "--status", "dropped").returncode == 0:
                errors.append("finishing an already closed milestone must fail")
            _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
            held = _run_vault_cli(script, project, "roadmap", "--write")
            if json.loads(held.stdout).get("commit") != "deferred" or ctl.status(project)["dirty"].count("Inbox.md") != 1:
                errors.append("`roadmap --write` must not sync user edits into its own commit")

        # Git: the migration commit, idempotence, and deferral while the vault holds user edits.
        if shutil.which("git") is not None:
            with temp_workspace() as project:
                _git(project, "init", "-q", "-b", "main")
                _write_note(project / "a.txt", "a\n")
                _git(project, "add", "a.txt")
                _git(project, "commit", "-q", "-m", "init")
                ctl.ensure(project)
                vault = project / "project-vault"
                _git(vault, "rm", "-q", ".vault-schema", "ROADMAP.md")
                _git(vault, "commit", "-q", "-m", "claude(boot): simulate a pre-schema-4 vault")
                _write_note(vault / "Inbox.md", "# Inbox\nuser edit\n")
                info = ctl.ensure(project)
                if "deferred" not in info.get("migration", "") or (vault / ".vault-schema").exists():
                    errors.append(f"migration must defer while the vault has user edits: {info}")
                _git(vault, "commit", "-q", "-am", "user: edit")
                before = len(_git(vault, "log", "--format=%h").stdout.split())
                info = ctl.ensure(project)
                subjects = _git(vault, "log", "--format=%s").stdout.splitlines()
                if info.get("migrated") != "schema 4" or subjects[0] != "claude(migrate): vault schema 4" \
                        or len(subjects) != before + 1 or _git(vault, "status", "--porcelain").stdout.strip():
                    errors.append(f"git migration commit wrong: {info} {subjects[:2]}")
                ctl.ensure(project)
                if len(_git(vault, "log", "--format=%h").stdout.split()) != before + 1:
                    errors.append("git migration is not idempotent")
                created = _run_vault_cli(script, project, "new-m", "-m", "Git milestone")
                if created.returncode or _git(vault, "log", "-1", "--format=%s").stdout.strip() != "claude(new-m): M1 Git milestone" \
                        or _git(vault, "status", "--porcelain").stdout.strip():
                    errors.append(f"git `new-m` must leave the vault committed: {created.stderr.strip()}")
                if len((vault / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()) != 1:
                    errors.append("git-mode events were not appended once per operation")

        # Guard grammar: milestone subcommands and flags pass; metacharacters and retired commands stay rejected.
        hook = load_hook("vault_guard")
        with temp_workspace() as project:
            (project / "project-vault").mkdir()
            ctl_cmd = "py -3 .claude/hooks/vault_ctl.py "

            def allowed(command: str) -> bool:
                payload_ = vault_hook_payload("Bash", {"command": ctl_cmd + command}, project)
                return hook.evaluate_vault_call(payload_, project)[0]

            for command in ("status", "diff", "open", "log -n 5", "commit --actor claude -m \"claude(organize): notes\"",
                            "new-m -m \"Do x\"", "new-m -m \"a\"",
                            "new-m -m \"x\" --mtype audit --series normal --depends-on M1,M2",
                            "new-m --series fix --mtype fix -m \"Hotfix (urgent) #12\"",
                            "new-m --depends-on M1 -m \"x\" --mtype build",
                            "new-m -m \"a.b,c:d(e)/f#g+h=i@j_k-l'm\"",
                            "dissect M3", "m-set M3 --status blocked", "wp-check M3", "wp-check M3 --write", "wp-ready M3",
                            "wp-set M3.WP1,M3.WP2 --status done", "roadmap", "roadmap --write", "finish M3",
                            "finish M3 --status dropped"):
                if not allowed(command):
                    errors.append(f"vault guard blocked a legitimate command: {command!r}")
            for command in ("new-m -m \"x\"; rm -rf src", "new-m -m \"x $(whoami)\"", "new-m -m \"x`id`\"",
                            "new-m -m \"x\" | cat", "new-m -m \"x\" > out.txt", "new-m -m \"x\" --depends-on M1 && echo x",
                            "new-m -m \"x\" --project C:/x", "new-m -m \"x\" --pr C:/x", "new-m --project C:/x -m \"x\"",
                            "status --p x", "roadmap --write; rm -rf src", "roadmap && echo x", "roadmap > out.txt",
                            "wp-set M3.WP1 --status done; id", "wp-set $(id) --status done", "finish M3 `whoami`",
                            "dissect M3 | cat", "-m \"x\"", "-m \"x\" unknown-subcommand", "unknown-subcommand",
                            "new-m -m \"x\" -m \"y\"", "new-m -m \"x\"y", "new-m -m \"\"", "new-m -m \"x\\\\y\"",
                            "new-m -m 'x y'", "new-m -m \"" + "a" * 201 + "\"", "new-m -m \"xé\"", "new-m -m \"x\ty\"",
                            "new-m -m \"x\x01y\"", "new-m -m x",
                            "ensure", "session-start", "prompt-check", "queue", "tracker", "next-id task",
                            "log-event --entity M1 --type x --actor user -m \"x\"", "suggest M1",
                            "new --kind task -m \"x\"") + tuple(f"new-m -m \"x{ch}y\"" for ch in ";&|<>%^$`\\\"!*?[]{}~"):
                if allowed(command):
                    errors.append(f"vault guard allowed a disallowed command: {command!r}")
    finally:
        if saved is not None:
            os.environ["CLAUDE_VAULT_DISABLE"] = saved


def check_vault_retired_commands() -> None:
    """The T-/I- note system, queue, tracker, and cloud `suggest` are gone: the guard, parser, and hooks agree."""
    hook = load_hook("vault_guard")
    ctl_module = load_hook("vault_ctl")
    base = "py -3 .claude/hooks/vault_ctl.py"
    with temp_workspace() as project:
        (project / "project-vault").mkdir()

        def verdict(command: str) -> bool:
            return hook.evaluate_vault_call(vault_hook_payload("Bash", {"command": command}, project), project)[0]

        for tail in ("suggest M1", "suggest T-0001", "suggest T-0001 --task title", "suggest I-0012 --task all",
                     "queue", "queue --write-view", "tracker", "next-id task", "next-id issue",
                     "log-event --entity M1 --type started --actor claude -m \"go\"",
                     "new --kind task -m \"x\"", "new --kind issue --parent I-0001 -m \"x\"",
                     "new-m --kind task -m \"x\"; id"):
            if verdict(f"{base} {tail}"):
                errors.append(f"vault guard allowed the retired command `{tail}`")
        if verdict("py -3 other.py suggest T-0001"):
            errors.append("vault guard allowed a retired command through another script")
        if not verdict(f"{base} status"):
            errors.append("vault guard no longer allows `status`")

    with temp_workspace() as project:
        for argv in (("suggest", "M1"), ("queue",), ("tracker",), ("next-id", "task"), ("new", "--kind", "task", "-m", "x"),
                     ("log-event", "--entity", "M1", "--type", "x", "--actor", "user", "-m", "x")):
            proc = _run_vault_cli(ROOT / "hooks" / "vault_ctl.py", project, *argv)
            if proc.returncode == 0 or "invalid choice" not in proc.stderr:
                errors.append(f"vault_ctl must reject the retired subcommand {argv[0]!r} as an invalid choice")

    retired_api = [name for name in ("next_id", "render_tracker", "write_tracker", "compute_queue", "load_notes", "suggest")
                   if hasattr(ctl_module, name)]
    if retired_api:
        errors.append(f"vault_ctl still exposes retired functions: {retired_api}")
    body = "".join(inspect.getsource(getattr(ctl_module, name))
                   for name in ("build_session_start", "build_prompt_check", "_run_hook"))
    if "suggest" in body or "cloud_infer" in body:
        errors.append("session-start/prompt-check code references suggest or cloud_infer")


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
    if (ROOT / "VERSION").read_text(encoding="utf-8").strip() != "1.11.0":
        errors.append("VERSION is not 1.11.0")
    handoff = ROOT / "skills" / "session-handoff" / "SKILL.md"
    if not handoff.is_file():
        errors.append("skills/session-handoff/SKILL.md is missing")
    elif "session-handoff" not in (AGENTS / "orchestrator.md").read_text(encoding="utf-8"):
        errors.append("orchestrator does not point to the session-handoff skill")

def check_docs() -> None:
    docs = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.md"))
    if "1.11.0" not in docs:
        errors.append("docs do not mention 1.11.0")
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
        ("vault schema 4", check_vault_schema4),
        ("vault retired commands", check_vault_retired_commands),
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
