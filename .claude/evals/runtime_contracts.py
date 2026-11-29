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
        "orchestrator": {"research-lead", "planning-lead", "implementation-lead", "testing-lead", "audit-lead", "micro-reader", "roadmap-writer"},
        "research-lead": {"research-worker", "micro-reader"},
        "planning-lead": {"plan-worker", "micro-reader", "roadmap-writer"},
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
    if str(agent("orchestrator").get("tools", "")) != "Agent(research-lead, planning-lead, implementation-lead, testing-lead, audit-lead, micro-reader, roadmap-writer)":
        errors.append("orchestrator is not restricted to approved Agent dispatch only")
    orch_text = (AGENTS / "orchestrator.md").read_text(encoding="utf-8").lower()
    if "only permitted tool" not in orch_text or "runs inside an agent" not in orch_text:
        errors.append("orchestrator agent-only boundary is not explicit")
    if tools_for("micro-reader") != {"Read", "Grep", "Glob", "mcp__gortex__explore", "mcp__gortex__search", "mcp__gortex__read", "mcp__gortex__relations", "mcp__gortex__trace", "mcp__gortex__capabilities"}:
        errors.append("micro-reader capability drifted")
    for name in ["research-worker", "plan-worker", "implementation-worker", "test-runner", "audit-worker", "micro-reader"]:
        if "Agent" not in disallowed_for(name):
            errors.append(f"{name} must disallow Agent")
    if "Bash" in tools_for("audit-worker") or {"Edit", "Write"} & tools_for("audit-worker"):
        errors.append("audit-worker must remain capability-level read-only")
    for name in ["testing-lead", "test-runner"]:
        if not {"Edit", "Write"}.issubset(disallowed_for(name)):
            errors.append(f"{name} must disallow Edit and Write")
    writer = agent("roadmap-writer")
    if tools_for("roadmap-writer") != {"Read", "Write", "Edit", "Bash"}:
        errors.append(f"roadmap-writer tools drifted: {sorted(tools_for('roadmap-writer'))}")
    if not {"Agent", "WebSearch", "WebFetch", "Glob", "Grep"}.issubset(disallowed_for("roadmap-writer")):
        errors.append("roadmap-writer must disallow Agent, WebSearch, WebFetch, Glob, Grep")
    if writer.get("model") != "claude-haiku-5-5" or writer.get("effort") != "low" or writer.get("maxTurns") != 12:
        errors.append("roadmap-writer must be haiku-5-5, effort low, maxTurns 12")
    if "roadmap-protocol" not in str(writer.get("skills", "")):
        errors.append("roadmap-writer must preload the roadmap-protocol skill")
    if "permissionMode" in agent("planning-lead"):
        errors.append("planning-lead must not set permissionMode (it dispatches roadmap-writer, which needs Write)")
    if len(list(AGENTS.glob("*.md"))) != 13:
        errors.append(f"expected 13 agents, found {len(list(AGENTS.glob('*.md')))}")
    orch_lines = (AGENTS / "orchestrator.md").read_text(encoding="utf-8").count(chr(10))
    if orch_lines > 80:
        errors.append(f"orchestrator.md exceeds 80 lines ({orch_lines})")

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
    for script in ("agent_guard.py", "roadmap_guard.py", "stop_guard.py"):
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


def writer_agent_payload(parent: str, prompt: str) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "session_id": "runtime-test",
        "prompt_id": "prompt-runtime-test",
        "agent_type": parent,
        "tool_input": {"subagent_type": "roadmap-writer", "prompt": prompt},
    }


WRITER_PARENTS = ("orchestrator", "planning-lead")
WRITER_DENIED_PARENTS = ("research-lead", "implementation-lead", "testing-lead", "audit-lead", "micro-reader",
                         "research-worker", "plan-worker", "implementation-worker", "test-runner", "audit-worker",
                         "roadmap-writer", "vault-keeper")


def check_writer_guard() -> None:
    guard = load_guard()
    header = "ROADMAP OP: add\nitem: ship the thing"
    for parent in WRITER_PARENTS:
        ok, reason, state = guard.evaluate_agent_call(writer_agent_payload(parent, header), None)
        if not ok:
            errors.append(f"agent guard rejected a valid roadmap-writer call from {parent}: {reason}")
            continue
        if state.get("writer_consumed") != 1 or state.get("consumed", 0) != 0 or "class" in state:
            errors.append(f"roadmap-writer call from {parent} must increment writer_consumed only (not consumed/class)")
    # Header accept/reject. The header must be its own line; Mn is M1+ without leading zeros.
    for good in ("ROADMAP OP: add", "ROADMAP OP: plan M3", "ROADMAP OP: mark M12", "ROADMAP OP: add   ",
                 "ROADMAP OP: add\r\nitem: x", "context first\nROADMAP OP: mark M1\nmore"):
        for parent in WRITER_PARENTS:
            ok, reason, _ = guard.evaluate_agent_call(writer_agent_payload(parent, good), None)
            if not ok:
                errors.append(f"agent guard rejected a valid roadmap-writer header {good!r} from {parent}: {reason}")
    for bad in ("add an item to the roadmap", "VAULT OP: sync", "VAULT OP: update", "ROADMAP OP: begin", "ROADMAP OP: begin M3",
                "please do ROADMAP OP: add", "ROADMAP OP: plan", "ROADMAP OP: mark", "ROADMAP OP: plan M0",
                "ROADMAP OP: plan M03", "ROADMAP OP: mark M", "ROADMAP OP: mark m3", "ROADMAP OP: mark M3 M4",
                "ROADMAP OP: mark M3x", "ROADMAP OP: add M3", "ROADMAP OP: delete", "ROADMAP OP:add",
                "roadmap op: add", "ORCHESTRATION CONTROL\nclass: SMALL", ""):
        for parent in WRITER_PARENTS:
            ok, _, _ = guard.evaluate_agent_call(writer_agent_payload(parent, bad), None)
            if ok:
                errors.append(f"agent guard accepted a roadmap-writer call from {parent} with a bad header: {bad!r}")
    # A non-string prompt and a missing prompt never pass.
    for bad_prompt in (None, 7, ["ROADMAP OP: add"]):
        data = writer_agent_payload("orchestrator", "ROADMAP OP: add")
        data["tool_input"]["prompt"] = bad_prompt
        ok, _, _ = guard.evaluate_agent_call(data, None)
        if ok:
            errors.append(f"agent guard accepted a roadmap-writer call with prompt {bad_prompt!r}")
    # Cap of 16 per prompt, shared across both parents.
    if guard.WRITER_CALL_CAP != 16:
        errors.append(f"WRITER_CALL_CAP should be 16, got {guard.WRITER_CALL_CAP}")
    state = None
    for i in range(guard.WRITER_CALL_CAP):
        parent = WRITER_PARENTS[i % 2]
        ok, _, state = guard.evaluate_agent_call(writer_agent_payload(parent, "ROADMAP OP: mark M1"), state)
        if not ok:
            errors.append(f"agent guard rejected roadmap-writer call {i + 1} of {guard.WRITER_CALL_CAP} ({parent})")
            break
    else:
        for parent in WRITER_PARENTS:
            ok, _, _ = guard.evaluate_agent_call(writer_agent_payload(parent, "ROADMAP OP: mark M1"), state)
            if ok:
                errors.append(f"agent guard failed to block the 17th roadmap-writer call from {parent} (cap is shared)")
    # Only the orchestrator and planning-lead may spawn it; vault-keeper is no longer a valid child anywhere.
    for parent in WRITER_DENIED_PARENTS:
        ok, _, _ = guard.evaluate_agent_call(writer_agent_payload(parent, header), None)
        if ok:
            errors.append(f"{parent} was allowed to spawn roadmap-writer")
    if guard.ALLOWED_CHILDREN.get("roadmap-writer"):
        errors.append("roadmap-writer must not be allowed to spawn anything")
    for parent, children in guard.ALLOWED_CHILDREN.items():
        if "vault-keeper" in children:
            errors.append(f"{parent} still lists vault-keeper as an allowed child")
        if ("roadmap-writer" in children) != (parent in WRITER_PARENTS):
            errors.append(f"roadmap-writer child permission wrong for {parent}")
    data = writer_agent_payload("orchestrator", "VAULT OP: sync")
    data["tool_input"]["subagent_type"] = "vault-keeper"
    ok, _, _ = guard.evaluate_agent_call(data, None)
    if ok:
        errors.append("guard accepted the retired vault-keeper child")
    # An exhausted main budget does not block writer calls, and writer calls never consume it.
    exhausted = None
    for i in range(6):
        ok, _, exhausted = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 6 - i), exhausted)
    ok, _, after = guard.evaluate_agent_call(writer_agent_payload("orchestrator", header), exhausted)
    if not ok or after.get("consumed") != 6 or after.get("class") != "SMALL" or after.get("writer_consumed") != 1:
        errors.append("roadmap-writer call must pass with an exhausted main budget and leave consumed/class unchanged")
    ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "SMALL", 1), after)
    if ok:
        errors.append("main budget exhaustion no longer blocks ordinary calls after a roadmap-writer call")
    # A writer call before classification must not pin the task class.
    ok, _, state = guard.evaluate_agent_call(writer_agent_payload("planning-lead", header), None)
    ok2, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader", "COMPLEX", 24), state)
    if not ok2:
        errors.append("a roadmap-writer call before classification blocked a later COMPLEX call")
    # The pre-1.12.0 ledger key `vault_consumed` is ignored: it neither blocks nor counts toward the writer cap.
    ok, _, migrated = guard.evaluate_agent_call(writer_agent_payload("orchestrator", header), {"vault_consumed": 16})
    if not ok or migrated.get("writer_consumed") != 1:
        errors.append("a legacy vault_consumed ledger key must be ignored by the roadmap-writer cap")
    ok, _, _ = guard.evaluate_agent_call(payload("orchestrator", "micro-reader"), {"vault_consumed": 16, "consumed": 0})
    if not ok:
        errors.append("a legacy vault_consumed ledger key broke an ordinary Agent call")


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
    root = Path(tempfile.mkdtemp(prefix="roadmap-contract-")).resolve()
    try:
        yield root
    finally:
        _force_rmtree(root)


def roadmap_payload(tool, tool_input, cwd: Path, agent_type=...) -> dict:
    data = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}
    if agent_type is ...:
        agent_type = "roadmap-writer"
    if agent_type is not None:
        data["agent_type"] = agent_type
    return data


def _run_roadmap_hook(project: Path, data, raw: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["CLAUDE_PROJECT_DIR"] = str(project)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    text = raw if raw is not None else json.dumps(data)
    return subprocess.run([sys.executable, "-B", str(ROOT / "hooks" / "roadmap_guard.py")], input=text,
                          capture_output=True, text=True, timeout=30, env=env)


def check_roadmap_guard() -> None:
    hook = load_hook("roadmap_guard")
    with temp_workspace() as base:
        project = base / "proj"
        sibling = base / "proj-evil"
        for directory in (project / "docs", project / ".claude" / "tools", project / ".git", project / "sub", sibling):
            directory.mkdir(parents=True)
        for rel in ("ROADMAP.md", "docs/ROADMAP.md", "sub/ROADMAP.md", "NOTES.md", "ROADMAP.mdx",
                    ".claude/tools/roadmap_check.py", ".claude/tools/other.py", ".git/config"):
            (project / rel).write_text("x\n", encoding="utf-8")
        (sibling / "ROADMAP.md").write_text("x\n", encoding="utf-8")

        def allowed(tool, tool_input, cwd=project, agent=...) -> tuple[bool, str]:
            return hook.evaluate_roadmap_call(roadmap_payload(tool, tool_input, cwd, agent), project)

        abs_roadmap = str(project / "ROADMAP.md")
        path_allow = [abs_roadmap, abs_roadmap.replace("\\", "/"), "ROADMAP.md", "./ROADMAP.md"]
        if os.name == "nt":
            path_allow.append(abs_roadmap.upper())
            path_allow.append(abs_roadmap.lower())
        for tool in ("Read", "Write", "Edit"):
            for raw in path_allow:
                ok, reason = allowed(tool, {"file_path": raw})
                if not ok:
                    errors.append(f"roadmap_guard denied {tool} {raw!r}: {reason}")
            denied = [str(project / "docs" / "ROADMAP.md"), "docs/ROADMAP.md", "sub/ROADMAP.md", str(project / "NOTES.md"),
                      str(project / "ROADMAP.mdx"), str(project / ".claude" / "settings.json"),
                      str(project / ".claude" / "tools" / "roadmap_check.py"), ".claude/agents/roadmap-writer.md",
                      str(project / ".git" / "config"), ".git/config", str(sibling / "ROADMAP.md"),
                      str(project) + "-evil/ROADMAP.md", str(project / "ROADMAP.md") + ".bak", str(base / "ROADMAP.md"),
                      str(project), str(project / "sub"), "..", "../ROADMAP.md", "docs/../ROADMAP.md",
                      str(project / "docs" / ".." / "ROADMAP.md"), "../proj-evil/ROADMAP.md", "/etc/passwd", "ROADMAP.md/x"]
            for raw in denied:
                ok, _ = allowed(tool, {"file_path": raw})
                if ok:
                    errors.append(f"roadmap_guard allowed {tool} {raw!r}")
            for bad_input in (None, [], "ROADMAP.md", {}, {"file_path": None}, {"file_path": 7}, {"file_path": ""},
                              {"file_path": "   "}, {"file_path": ["ROADMAP.md"]}, {"path": "ROADMAP.md"}):
                ok, _ = allowed(tool, bad_input)
                if ok:
                    errors.append(f"roadmap_guard allowed {tool} with tool_input {bad_input!r}")
        # Relative paths resolve against the payload cwd, not the project root.
        ok, _ = allowed("Edit", {"file_path": "ROADMAP.md"}, cwd=project / "docs")
        if ok:
            errors.append("roadmap_guard resolved a relative file_path against the project root instead of the payload cwd")
        ok, _ = allowed("Edit", {"file_path": "../ROADMAP.md"}, cwd=project / "docs")
        if ok:
            errors.append("roadmap_guard allowed a `..` path from a subdirectory cwd")
        ok, _ = allowed("Edit", {"file_path": abs_roadmap}, cwd=project / "docs")
        if not ok:
            errors.append("roadmap_guard denied the absolute ROADMAP.md path from a subdirectory cwd")
        # Tools outside the writer's fixed set are denied (fail closed).
        for tool in ("Grep", "Glob", "Agent", "WebSearch", "WebFetch", "NotebookEdit", "Skill", "mcp__x__y", None, 5):
            ok, _ = allowed(tool, {"pattern": "x", "file_path": abs_roadmap})
            if ok:
                errors.append(f"roadmap_guard allowed the {tool!r} tool for roadmap-writer")
        # Bash: only the exact checker invocation.
        script_rel = ".claude/tools/roadmap_check.py"
        script_abs = str(project / ".claude" / "tools" / "roadmap_check.py")
        bash_allow = [f"py -3 {script_rel}", f"py -3 {script_rel} ROADMAP.md", f"py -3 {script_rel} --ready M3",
                      f"py -3 {script_rel} --ready M12 ROADMAP.md", f"py -3 {script_rel} --ready M3 {abs_roadmap}",
                      f"py -3 ./{script_rel} ROADMAP.md", f"  py -3 {script_rel}  "]
        if " " not in script_abs and " " not in abs_roadmap:
            bash_allow += [f"py -3 {script_abs}", f"py -3 {script_abs} {abs_roadmap}", f"py -3 {script_abs} --ready M1 ROADMAP.md",
                           "py -3 " + script_abs.replace(chr(92), "/") + " ROADMAP.md"]
        for command in bash_allow:
            ok, reason = allowed("Bash", {"command": command})
            if not ok:
                errors.append(f"roadmap_guard denied the validator form {command!r}: {reason}")
        bash_deny = [f"py -3 {script_rel} --project .", f"py -3 {script_rel} --project={project}", f"py -3 {script_rel} --proj .",
                     f"py -3 {script_rel} --pro .", f"py -3 {script_rel} --pr .", f"py -3 {script_rel} --p .",
                     f"py -3 {script_rel} -m", f"py -3 -m {script_rel}", "py -3 -m http.server", f"py -3 {script_rel};",
                     f"py -3 {script_rel}; rm -rf .", f"py -3 {script_rel} && echo hi", f"py -3 {script_rel} || true",
                     f"py -3 {script_rel} | cat", f"py -3 {script_rel} > ROADMAP.md", f"py -3 {script_rel} $(id)",
                     f"py -3 {script_rel} `id`", f"py -3 {script_rel} \"ROADMAP.md\"", f"py -3 {script_rel}\nrm -rf .",
                     f"py -3 {script_rel}\r\nid", f"py -3 {script_rel} ROADMAP.md ROADMAP.md",
                     f"py -3 {script_rel} ROADMAP.md docs/ROADMAP.md", f"py -3 {script_rel} docs/ROADMAP.md",
                     f"py -3 {script_rel} {sibling / 'ROADMAP.md'}", f"py -3 {script_rel} NOTES.md",
                     f"py -3 {script_rel} --ready m3", f"py -3 {script_rel} --ready M0", f"py -3 {script_rel} --ready M03",
                     f"py -3 {script_rel} --ready M", f"py -3 {script_rel} --ready", f"py -3 {script_rel} --ready M3x",
                     f"py -3 {script_rel} --ready=M3", f"py -3 {script_rel} --ready M3 --ready M4",
                     f"py -3 {script_rel} ROADMAP.md --ready M3", f"py -3 {script_rel} --unknown",
                     "py -3 .claude/tools/other.py", "py -3 .claude/tools/other.py ROADMAP.md", "py -3 NOTES.md",
                     "py -3 sub/roadmap_check.py", f"py -3 ../{script_rel}", "py -3", "py", f"py {script_rel}",
                     f"py -2 {script_rel}", f"python {script_rel}", f"python3 {script_rel}",
                     "ls", "cat ROADMAP.md", "rm ROADMAP.md", "git status", "", "   "]
        for command in bash_deny:
            ok, _ = allowed("Bash", {"command": command})
            if ok:
                errors.append(f"roadmap_guard allowed the Bash command {command!r}")
        for bad_input in (None, [], {}, {"command": None}, {"command": 7}, {"command": ["py"]}):
            ok, _ = allowed("Bash", bad_input)
            if ok:
                errors.append(f"roadmap_guard allowed Bash with tool_input {bad_input!r}")
        # Everyone else, and every other event, passes through untouched.
        for agent_type in ("orchestrator", "implementation-lead", "implementation-worker", "micro-reader", "vault-keeper",
                           "totally-unknown-agent", None, 7, ""):
            for tool, tool_input in (("Write", {"file_path": str(project / "NOTES.md")}), ("Bash", {"command": "rm -rf ."}),
                                     ("Grep", {"pattern": "x"}), ("Read", None)):
                ok, _ = hook.evaluate_roadmap_call(roadmap_payload(tool, tool_input, project, agent_type), project)
                if not ok:
                    errors.append(f"roadmap_guard blocked {tool} for non-writer agent {agent_type!r}")
        ok, _ = hook.evaluate_roadmap_call({"hook_event_name": "PostToolUse", "agent_type": "roadmap-writer", "tool_name": "Bash",
                                            "tool_input": {"command": "rm -rf ."}, "cwd": str(project)}, project)
        if not ok:
            errors.append("roadmap_guard acted on a non-PreToolUse event")

        # Process-level exit codes: 0 allowed, 2 writer violation or internal error, non-blocking for everyone else.
        def run(tool, tool_input, agent_type=...):
            return _run_roadmap_hook(project, roadmap_payload(tool, tool_input, project, agent_type))

        proc = run("Edit", {"file_path": "ROADMAP.md"})
        if proc.returncode != 0:
            errors.append(f"roadmap_guard.py exit {proc.returncode} (want 0) for an allowed writer Edit: {proc.stderr.strip()}")
        proc = run("Bash", {"command": f"py -3 {script_rel} --ready M3"})
        if proc.returncode != 0:
            errors.append(f"roadmap_guard.py exit {proc.returncode} (want 0) for the allowed checker command: {proc.stderr.strip()}")
        for tool, tool_input in (("Write", {"file_path": "docs/ROADMAP.md"}), ("Edit", {"file_path": "../x"}),
                                 ("Bash", {"command": "ls"}), ("Grep", {"pattern": "x"}), ("Glob", {"pattern": "*"}),
                                 ("Agent", {"subagent_type": "micro-reader"}), ("Read", {"file_path": None}),
                                 ("Read", {"file_path": "ROADMAP.md\x00.txt"})):
            proc = run(tool, tool_input)
            if proc.returncode != 2:
                errors.append(f"roadmap_guard.py exit {proc.returncode} (want 2) for denied writer {tool} {tool_input!r}")
            elif not proc.stderr.strip():
                errors.append(f"roadmap_guard.py denied writer {tool} without an explanatory stderr message")
        for agent_type in ("orchestrator", "implementation-worker", "vault-keeper", "unknown-agent", None):
            proc = run("Write", {"file_path": "docs/NOTES.md"}, agent_type)
            if proc.returncode == 2:
                errors.append(f"roadmap_guard.py blocked a non-writer agent ({agent_type!r})")
        proc = _run_roadmap_hook(project, None, raw="not json {{{")
        if proc.returncode != 1:
            errors.append(f"roadmap_guard.py garbage stdin exit {proc.returncode} (want 1: non-blocking when the agent is unknown)")
        proc = _run_roadmap_hook(project, None, raw="[]")
        if proc.returncode != 1:
            errors.append(f"roadmap_guard.py non-object payload exit {proc.returncode} (want 1)")
        proc = _run_roadmap_hook(project, None, raw=json.dumps({"hook_event_name": "PreToolUse", "agent_type": "roadmap-writer",
                                                                  "tool_name": "Write", "tool_input": {"file_path": 5}, "cwd": 12}))
        if proc.returncode != 2:
            errors.append(f"roadmap_guard.py malformed writer payload exit {proc.returncode} (want 2, fail closed)")
    # The shipped surface: vault machinery is gone and the roadmap tooling is present.
    for rel in ("hooks/vault_ctl.py", "hooks/vault_guard.py", "agents/vault-keeper.md", "skills/vault-protocol/SKILL.md",
                "docs/VAULT.md"):
        if (ROOT / rel).exists():
            errors.append(f"{rel} was removed in 1.12.0 but is still shipped")
    for rel in ("hooks/roadmap_guard.py", "tools/roadmap_check.py", "agents/roadmap-writer.md",
                "skills/roadmap-protocol/SKILL.md", "docs/ROADMAP.md", "docs/UPGRADE-1.12.0.md"):
        if not (ROOT / rel).is_file():
            errors.append(f"{rel} is missing")


def check_roadmap_wiring() -> None:
    settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
    hooks = settings.get("hooks", {})
    if set(hooks) != {"PreToolUse", "SubagentStop", "Stop", "SessionEnd", "SessionStart"}:
        errors.append(f"settings hook events drifted: {sorted(hooks)} (1.12.0 adds only the gortex SessionStart; no UserPromptSubmit)")
    session = hooks.get("SessionStart", [])
    shipped = session[0].get("hooks", []) if isinstance(session, list) and len(session) == 1 and isinstance(session[0], dict) else []
    args = shipped[0].get("args", []) if shipped and isinstance(shipped[0], dict) else []
    if not (len(shipped) == 1 and isinstance(shipped[0], dict) and "matcher" not in session[0]
            and shipped[0].get("type") == "command" and shipped[0].get("command") == "powershell"
            and len(args) >= 2 and args[-2] == "-File" and str(args[-1]).endswith("/.claude/hooks/gortex_session_start.ps1")
            and shipped[0].get("timeout") == 30):
        errors.append(f"SessionStart must be exactly the shipped gortex hook (powershell -File .../gortex_session_start.ps1, timeout 30), got {session!r}")
    pre = hooks.get("PreToolUse", [])
    if len(pre) != 2:
        errors.append(f"PreToolUse should have exactly the Agent and roadmap entries, got {len(pre)}")
    entry = next((e for e in pre if "roadmap_guard.py" in " ".join(hook_ref(h) for h in e.get("hooks", []))), None)
    if entry is None:
        errors.append("roadmap_guard.py is not wired into PreToolUse")
    else:
        if set(str(entry.get("matcher", "")).split("|")) != {"Write", "Edit", "Bash", "Read", "Grep", "Glob"}:
            errors.append(f"roadmap_guard matcher drifted: {entry.get('matcher')!r}")
        for hook in entry.get("hooks", []):
            if "onFailure" in hook:
                errors.append("roadmap_guard hook must not set onFailure (the script fails closed itself, only for the writer)")
            if hook.get("type") != "command":
                errors.append("roadmap_guard hook must be a command hook")
    agent_entry = next((e for e in pre if e.get("matcher") == "Agent"), None)
    if not agent_entry or not any(h.get("onFailure") == "block" and "agent_guard.py" in hook_ref(h) for h in agent_entry.get("hooks", [])):
        errors.append("Agent PreToolUse hook must run agent_guard.py with onFailure block")
    if "Bash(py -3 *roadmap_check.py *)" not in settings.get("permissions", {}).get("allow", []):
        errors.append("settings.json does not allow the roadmap_check.py Bash command")
    if "roadmap-writer" in str(next((e.get("matcher") for e in hooks.get("SubagentStop", [])), "")):
        errors.append("SubagentStop completion review should not cover roadmap-writer (bookkeeping agent)")
    for path in (ROOT / "settings.json", *sorted((ROOT / "hooks").glob("*.py")), *sorted(AGENTS.glob("*.md"))):
        text = path.read_text(encoding="utf-8").lower()
        for word in ("obsidian", "vault_ctl", "vault_guard", "vault-keeper"):
            if word in text:
                errors.append(f"{path.relative_to(PROJECT)} still references {word!r}")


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
    # 1.9.0: Context7 is scoped to research-lead alone. Playwright is allowed only in the testing agents (restored after 1.12.0).
    playwright_agents = {"testing-lead", "test-runner"}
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
        if name in playwright_agents:
            if "@playwright/mcp@1" not in servers:
                errors.append(f"{name} missing pinned Playwright MCP (@playwright/mcp@1)")
        elif "playwright" in servers:
            errors.append(f"{name} must not ship Playwright MCP (testing-lead and test-runner only)")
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
    if (ROOT / "VERSION").read_text(encoding="utf-8").strip() != "1.12.0":
        errors.append("VERSION is not 1.12.0")
    handoff = ROOT / "skills" / "session-handoff" / "SKILL.md"
    if not handoff.is_file():
        errors.append("skills/session-handoff/SKILL.md is missing")
    elif "session-handoff" not in (AGENTS / "orchestrator.md").read_text(encoding="utf-8"):
        errors.append("orchestrator does not point to the session-handoff skill")

def check_docs() -> None:
    docs = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.md"))
    if "1.12.0" not in docs:
        errors.append("docs do not mention 1.12.0")
    if "roadmap_guard.py" not in docs or "roadmap_check.py" not in docs or "ROADMAP.md" not in docs:
        errors.append("docs do not describe the roadmap-writer guard, the roadmap checker, and ROADMAP.md")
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
        ("roadmap-writer agent guard", check_writer_guard),
        ("roadmap tool guard", check_roadmap_guard),
        ("roadmap wiring", check_roadmap_wiring),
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
