#!/usr/bin/env python3
"""Standalone check for milestones / work packages (schema 4, single-file ROADMAP.md).

Run from claude/: py -3 -B evals/milestone_check.py

Covers hooks/vault_ctl.py (new-m, dissect, m-set, wp-check, wp-ready, wp-set, roadmap, finish, session-start,
prompt-check, malformed-marker failures, schema 3 -> 4 migration), hooks/vault_guard.py (path and subcommand
allowance, removed subcommands) and hooks/agent_guard.py (vault-keeper cap and `VAULT OP` header).
Every scenario runs in a throw-away project directory under the system temp dir; the real vault is never touched.
Exit 0 and a final `RESULT: PASS` line mean every check passed.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
CTL_PATH = ROOT / "hooks" / "vault_ctl.py"
FAILURES: list[str] = []
CLI_TIMEOUT = 30


def load_hook(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "hooks" / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctl = load_hook("vault_ctl")
guard = load_hook("vault_guard")
agent = load_hook("agent_guard")


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"PASS {name}")
    else:
        FAILURES.append(name)
        print(f"FAIL {name}" + (f": {detail}" if detail else ""))


def _force_remove(function, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    function(path)


@contextmanager
def workspace():
    root = Path(tempfile.mkdtemp(prefix="milestone-check-")).resolve()
    try:
        yield root
    finally:
        shutil.rmtree(root, onerror=_force_remove)


def fresh_vault(project: Path) -> Path:
    """Plain (no-git) vault born at the current schema, with a manifest so dirty detection works."""
    vault = project / "project-vault"
    ctl._write_seed_files(vault)
    ctl._write_manifest(vault)
    return vault


def cli(project: Path, *args: str, env_extra: dict[str, str] | None = None,
        stdin_text: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("CLAUDE_VAULT_DISABLE", None)
    env.pop("CLAUDE_PROJECT_DIR", None)
    env.update(env_extra or {})
    stdin = {"input": stdin_text} if stdin_text is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run([sys.executable, "-B", str(CTL_PATH), "--project", str(project), *args], capture_output=True,
                          text=True, encoding="utf-8", timeout=CLI_TIMEOUT, env=env, cwd=str(project), **stdin)


@contextmanager
def no_git_env():
    """Environment override whose PATH holds no git, so the vault runs in manifest-based (plain) mode."""
    with workspace() as empty_bin:
        yield {"PATH": str(empty_bin)}


def ok_json(proc: subprocess.CompletedProcess):
    return json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None


# ---- roadmap fixtures -----------------------------------------------------------------------------------------

def row(wp: str, kind: str = "build", depth: str = "surface", deps: str = "-", scope: str = "src/a", calls: str = "2",
        status: str = "todo", title: str = "do the thing") -> str:
    return f"| {wp} | {title} | {kind} | {depth} | {deps} | {scope} | {calls} | {status} |"


def good_rows() -> list[str]:
    return [row("WP1", scope="src/a"), row("WP2", scope="src/b"),
            row("WP3", kind="review", depth="full", deps="WP1,WP2", scope="-")]


def spec(mid: str, rows="good", mtype: str = "build", deps: tuple[str, ...] = (), status: str = "planned",
         scope: str = "-", title: str | None = None) -> dict:
    """One milestone fixture: `rows` is "good", None (not dissected, no block) or an explicit list of table lines."""
    return {"id": mid, "rows": good_rows() if rows == "good" else rows, "mtype": mtype, "deps": list(deps),
            "status": status, "scope": scope, "title": title or f"Milestone {mid}"}


def roadmap_text(specs: list[dict], before: str = "", between: str = "", after: str = "",
                 matrix: str | None = None) -> str:
    """ROADMAP.md as a user or an older Claude run could have left it: list, optional matrix region, blocks."""
    lines = ["# Roadmap", ""]
    if before:
        lines += before.rstrip("\n").split("\n") + [""]
    list_rows = [f"| {s['id']} | {s['title']} | {s['mtype']} | {s['status']} | {','.join(s['deps']) or '-'} | "
                 f"{s['scope']} | 0/0 |" for s in specs]
    lines += [ctl.LIST_START, *ctl.LIST_HEADER, *list_rows, ctl.LIST_END, ""]
    if between:
        lines += between.rstrip("\n").split("\n") + [""]
    if matrix is not None:
        lines += [ctl.MATRIX_START, matrix, ctl.MATRIX_END, ""]
    if after:
        lines += after.rstrip("\n").split("\n") + [""]
    for s in specs:
        if s["rows"] is not None:
            lines += ctl._block_lines(s["id"], s["title"], [*ctl.WP_TABLE_HEADER, *s["rows"]], [],
                                      ["- 2026-01-01T00:00 dissected"]) + [""]
    return "\n".join(lines).rstrip("\n") + "\n"


def write_roadmap(vault: Path, text: str) -> Path:
    path = vault / "ROADMAP.md"
    path.write_text(text, encoding="utf-8", newline="\n")
    ctl._write_manifest(vault)
    return path


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def block_text(text: str, mid: str) -> str:
    return text[text.index(f"<!-- {mid}:start -->"):text.index(f"<!-- {mid}:end -->")]


def errors_of(project: Path, mid: str) -> list[str]:
    return ctl.wp_check(project, mid, False)["errors"]


def has(errors: list[str], *fragments: str) -> bool:
    return any(all(f in e for f in fragments) for e in errors)


def events_of(vault: Path) -> str:
    path = vault / "events" / "events.jsonl"
    return read(path) if path.exists() else ""


# ---- scenarios ------------------------------------------------------------------------------------------------

def check_validation() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        specs = [
            spec("M1"),
            spec("M2", [row("WP01"), row("WP0"), row("WP3", kind="review", depth="full", deps="WP01,WP0")]),
            spec("M3", [row("WP1"), row("WP1"), row("WP2", kind="review", depth="full", deps="WP1")]),
            spec("M4", mtype="fix"),
            spec("M5", mtype="audit"),
            spec("M6", mtype="weird"),
            spec("M7", status="started"),
            spec("M8", deps=("M9",)), spec("M9", deps=("M8",)),
            spec("M10", deps=("M99",)),
            spec("M11", deps=("M11",)),
            spec("M12", None),
            spec("M13", []),
            spec("M14", [row("WP1", deps="WP3"), row("WP2", deps="WP1"), row("WP3", deps="WP2"),
                         row("WP4", kind="review", depth="full", deps="WP1,WP2,WP3")]),
            spec("M15", [row("WP1", deps="WP9"), row("WP2", deps="WP2"),
                         row("WP3", kind="review", depth="full", deps="WP1,WP2")]),
            spec("M16", [row("WP1", depth="full"), row("WP2", kind="review", depth="full", deps="WP1")]),
            spec("M17", [row("WP1"), row("WP2")]),
            spec("M18", [row("WP1"), row("WP2", kind="review", depth="surface", deps="WP1")]),
            spec("M19", [row("WP1", kind="review", depth="surface"), row("WP2", kind="read")], mtype="audit"),
            spec("M20", [row("WP1", calls="0"), row("WP2", calls="7", title="t" * 61),
                         row("WP3", kind="review", depth="full", deps="WP1,WP2", status="started")]),
            spec("M21", [row("WP1", scope="../x"), row("WP2", scope="/abs"),
                         row("WP3", kind="review", depth="full", deps="WP1,WP2")]),
            spec("M22", ["| WP1 | t | build | surface | - | a | 2 |"]),
            spec("M23", [row("WP1", deps="foo"), row("WP2", kind="review", depth="full", deps="WP1")]),
            spec("M24", [row("WP1", kind="review", depth="full", scope="-")]),
            spec("M1000"), spec("M1001", mtype="perf"), spec("M1002", mtype="fix"),
        ]
        write_roadmap(vault, roadmap_text(specs))

        check("valid build milestone has no errors", errors_of(project, "M1") == [], str(errors_of(project, "M1")))
        check("a single review/full WP is a valid build graph", errors_of(project, "M24") == [], str(errors_of(project, "M24")))
        errs = errors_of(project, "M2")
        check("WP id format rejected", has(errs, "WP id 'WP01'") and has(errs, "WP id 'WP0'"), str(errs))
        check("duplicate WP id rejected", has(errors_of(project, "M3"), "duplicate WP id WP1"), str(errors_of(project, "M3")))
        check("normal series rejects fix mtype", has(errors_of(project, "M4"), "normal series"), str(errors_of(project, "M4")))
        check("fix series rejects build mtype", has(errors_of(project, "M1000"), "fix/perf series"),
              str(errors_of(project, "M1000")))
        check("fix series accepts perf and fix", errors_of(project, "M1001") == [] and errors_of(project, "M1002") == [],
              str((errors_of(project, "M1001"), errors_of(project, "M1002"))))
        check("normal series accepts audit with a review/full WP", errors_of(project, "M5") == [], str(errors_of(project, "M5")))
        check("unknown mtype rejected", has(errors_of(project, "M6"), "mtype 'weird'"), str(errors_of(project, "M6")))
        check("unknown milestone status rejected", has(errors_of(project, "M7"), "status 'started'"), str(errors_of(project, "M7")))
        check("milestone cycle detected", has(errors_of(project, "M8"), "milestone dependency cycle"), str(errors_of(project, "M8")))
        check("unknown milestone dependency detected", has(errors_of(project, "M10"), "unknown milestone M99"),
              str(errors_of(project, "M10")))
        check("milestone self dependency detected", has(errors_of(project, "M11"), "lists itself"), str(errors_of(project, "M11")))
        check("undissected milestone is not valid", has(errors_of(project, "M12"), "not dissected yet"), str(errors_of(project, "M12")))
        check("empty WP table is not valid", has(errors_of(project, "M13"), "no rows"), str(errors_of(project, "M13")))
        check("WP cycle detected", has(errors_of(project, "M14"), "WP dependency cycle"), str(errors_of(project, "M14")))
        errs = errors_of(project, "M15")
        check("unknown WP dependency detected", has(errs, "unknown WP WP9"), str(errs))
        check("WP self dependency detected", has(errs, "depends on itself"), str(errs))
        check("build WP must be depth surface", has(errors_of(project, "M16"), "build WP must have depth surface"),
              str(errors_of(project, "M16")))
        check("two sinks rejected", has(errors_of(project, "M17"), "exactly one final WP"), str(errors_of(project, "M17")))
        check("final WP must be review/full", has(errors_of(project, "M18"), "final WP must be kind review"),
              str(errors_of(project, "M18")))
        check("audit needs a review/full WP", has(errors_of(project, "M19"), "audit milestone needs"),
              str(errors_of(project, "M19")))
        errs = errors_of(project, "M20")
        check("calls range, title length, and WP status enforced",
              has(errs, "calls '0'") and has(errs, "calls '7'") and has(errs, "title must be") and has(errs, "status 'started'"),
              str(errs))
        errs = errors_of(project, "M21")
        check("scope entries must be plain relative prefixes", has(errs, "scope entry '../x'") and has(errs, "scope entry '/abs'"),
              str(errs))
        check("WP row column count enforced", has(errors_of(project, "M22"), "7 columns"), str(errors_of(project, "M22")))
        check("deps entry must be a WP id", has(errors_of(project, "M23"), "deps entry 'foo'"), str(errors_of(project, "M23")))

        for bad in ("M01", "m1", "M0", "X1"):
            proc = cli(project, "wp-check", bad)
            check(f"milestone id {bad!r} rejected", proc.returncode != 0 and "not a milestone id" in proc.stderr, proc.stderr)
        proc = cli(project, "wp-check", "M999")
        check("unknown milestone id reported", proc.returncode == 1 and "not found" in proc.stderr, proc.stderr)
        proc = cli(project, "wp-check", "M14")
        check("wp-check exits non-zero with specific errors", proc.returncode == 1 and "cycle" in proc.stderr, proc.stderr)
        proc = cli(project, "wp-check", "M1")
        check("wp-check exits zero for a valid milestone", proc.returncode == 0 and json.loads(proc.stdout)["ok"] is True,
              proc.stdout + proc.stderr)

    with workspace() as project:
        vault = fresh_vault(project)
        write_roadmap(vault, roadmap_text([spec("M1", None), spec("M1", None)]))
        proc = cli(project, "wp-check", "M1")
        check("duplicate milestone ids are reported", proc.returncode == 1 and "2 times" in proc.stderr, proc.stderr)


def ready_ids(project: Path, mid: str) -> list[str]:
    proc = cli(project, "wp-ready", mid)
    return [item["wp"] for item in json.loads(proc.stdout)] if proc.returncode == 0 else [f"ERR {proc.stderr}"]


def check_ready_and_set() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        rows = [row("WP1", scope="src/a"), row("WP2", scope="src/b"), row("WP3", scope="src/a/deep"),
                row("WP4", scope="docs"), row("WP5", scope="-"),
                row("WP6", kind="review", depth="full", deps="WP1,WP2,WP3,WP4,WP5", scope="-")]
        roadmap = write_roadmap(vault, roadmap_text([spec("M1", rows)]))
        # WP3 overlaps WP1 by prefix, WP5 has no scope (runs alone), WP6 waits on dependencies.
        check("wp-ready filters scope overlap, empty scope, and unmet deps", ready_ids(project, "M1") == ["WP1", "WP2", "WP4"],
              str(ready_ids(project, "M1")))

        proc = cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "running")
        check("wp-set accepts comma-separated ids", proc.returncode == 0 and len(json.loads(proc.stdout)["changed"]) == 2,
              proc.stdout + proc.stderr)
        text = read(roadmap)
        check("wp-set writes the row status, flips planned to in-progress, refreshes WPs, and logs in the block",
              "| WP1 | do the thing | build | surface | - | src/a | 2 | running |" in text
              and "| M1 | Milestone M1 | build | in-progress | - | - | 0/6 |" in text
              and "WP1 running" in block_text(text, "M1").split("### Log")[1], text)
        check("running WPs block overlapping and empty-scope candidates", ready_ids(project, "M1") == ["WP4"],
              str(ready_ids(project, "M1")))

        cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "done")
        check("done WPs release scope and update the WPs cell", ready_ids(project, "M1") == ["WP3", "WP4"]
              and "| M1 | Milestone M1 | build | in-progress | - | - | 2/6 |" in read(roadmap), str(ready_ids(project, "M1")))
        cli(project, "wp-set", "M1.WP3,M1.WP4", "--status", "done")
        check("empty-scope WP alone", ready_ids(project, "M1") == ["WP5"], str(ready_ids(project, "M1")))
        cli(project, "wp-set", "M1.WP5", "--status", "blocked")
        check("a blocked WP is not startable", ready_ids(project, "M1") == [], str(ready_ids(project, "M1")))
        cli(project, "wp-set", "M1.WP5", "--status", "done")
        check("review WP ready once every dependency is done", ready_ids(project, "M1") == ["WP6"], str(ready_ids(project, "M1")))

        bad = cli(project, "wp-set", "M1.WP9", "--status", "done")
        check("wp-set rejects an unknown WP", bad.returncode == 1 and "WP9" in bad.stderr, bad.stderr)
        bad = cli(project, "wp-set", "M1WP1", "--status", "done")
        check("wp-set rejects a malformed id", bad.returncode == 1 and "M<n>.WP<k>" in bad.stderr, bad.stderr)
        bad = cli(project, "wp-set", "M7.WP1", "--status", "done")
        check("wp-set rejects an unknown milestone", bad.returncode == 1 and "M7" in bad.stderr, bad.stderr)
        before = roadmap.read_bytes()
        bad = cli(project, "wp-set", "M1.WP1,M1.WP9", "--status", "todo")
        check("wp-set validates every target before writing", bad.returncode == 1 and roadmap.read_bytes() == before, bad.stderr)
        bad = cli(project, "wp-set", "M1.WP1", "--status", "finished")
        check("wp-set rejects an unknown status", bad.returncode != 0, bad.stderr)
        events = events_of(vault)
        check("wp-set appends wp-status events", '"entity": "M1.WP1"' in events and '"type": "wp-status"' in events, events)

        blocked = cli(project, "finish", "M1")
        check("finish refuses while the final review WP is open", blocked.returncode == 1 and "WPs are open" in blocked.stderr,
              blocked.stderr)

    with workspace() as project:
        vault = fresh_vault(project)
        write_roadmap(vault, roadmap_text([
            spec("M1", [row("WP1", scope="a"), row("WP2", scope="b"), row("WP3", kind="review", depth="full", deps="WP1,WP2")]),
            spec("M2", deps=("M1",))]))
        proc = cli(project, "wp-ready", "M2")
        check("wp-ready is empty while a milestone dependency is open",
              proc.returncode == 0 and json.loads(proc.stdout) == [] and "waits for milestone" in proc.stderr, proc.stdout + proc.stderr)
        opened = json.loads(cli(project, "open").stdout)
        check("open reports the next startable milestone", opened.get("next_milestone", {}).get("id") == "M1"
              and opened["active"] == [] and "roadmap_error" not in opened, str(opened))
        cli(project, "wp-set", "M1.WP1", "--status", "running")
        opened = json.loads(cli(project, "open").stdout)
        check("open lists an in-progress milestone as active and as next",
              [a["id"] for a in opened["active"]] == ["M1"] and opened["next_milestone"]["status"] == "in-progress", str(opened))
        cli(project, "m-set", "M1", "--status", "blocked")
        opened = json.loads(cli(project, "open").stdout)
        check("a blocked milestone is active but never next",
              [(a["id"], a["status"]) for a in opened["active"]] == [("M1", "blocked")] and opened["next_milestone"] is None,
              str(opened))


def check_finish_rules() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        audit_rows = [row("WP1", kind="read", depth="full", scope="src"), row("WP2", kind="review", depth="full", scope="-")]
        roadmap = write_roadmap(vault, roadmap_text([
            spec("M1"), spec("M2", audit_rows, mtype="audit"), spec("M3", None),
            spec("M4", [row("WP1", calls="9")]), spec("M5", audit_rows, mtype="audit")]))
        cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "done")
        cli(project, "wp-set", "M1.WP3", "--status", "dropped")
        proc = cli(project, "finish", "M1")
        check("finish requires the final review WP itself to be done",
              proc.returncode == 1 and "final review/full WP is done" in proc.stderr, proc.stderr)
        cli(project, "wp-set", "M1.WP3", "--status", "done")
        done = cli(project, "finish", "M1")
        text = read(roadmap)
        check("finish closes the milestone, logs it, and records an event",
              done.returncode == 0 and "| M1 | Milestone M1 | build | done | - | - | 3/3 |" in text
              and "- " in block_text(text, "M1").split("### Log")[1] and " done" in block_text(text, "M1").split("### Log")[1]
              and '"type": "completed"' in events_of(vault), done.stdout + done.stderr + text)
        again = cli(project, "finish", "M1")
        check("finish refuses an already closed milestone", again.returncode == 1 and "already done" in again.stderr, again.stderr)
        proc = cli(project, "wp-ready", "M1")
        check("wp-ready of a closed milestone is empty with a note",
              proc.returncode == 0 and json.loads(proc.stdout) == [] and "is done" in proc.stderr, proc.stdout + proc.stderr)
        proc = cli(project, "m-set", "M1", "--status", "planned")
        check("m-set does not reopen a closed milestone", proc.returncode == 1 and "already done" in proc.stderr, proc.stderr)

        cli(project, "wp-set", "M2.WP1,M2.WP2", "--status", "done")
        proc = cli(project, "finish", "M2")
        check("an audit milestone finishes once its review/full WP is done", proc.returncode == 0, proc.stderr)
        cli(project, "wp-set", "M5.WP1", "--status", "done")
        cli(project, "wp-set", "M5.WP2", "--status", "dropped")
        proc = cli(project, "finish", "M5")
        check("an audit milestone cannot finish with its review/full WP dropped",
              proc.returncode == 1 and "final review/full WP is done" in proc.stderr, proc.stderr)

        dropped = cli(project, "finish", "M3", "--status", "dropped")
        text = read(roadmap)
        check("finish --status dropped needs no WP work", dropped.returncode == 0
              and "| M3 | Milestone M3 | build | dropped | - | - | 0/0 |" in text, dropped.stderr + text)
        proc = cli(project, "m-set", "M3", "--status", "planned")
        check("m-set does not reopen a dropped milestone", proc.returncode == 1 and "already dropped" in proc.stderr, proc.stderr)
        proc = cli(project, "finish", "M4")
        check("finish refuses an invalid milestone", proc.returncode == 1 and "is not valid" in proc.stderr, proc.stderr)
        proc = cli(project, "finish", "M99")
        check("finish reports an unknown milestone", proc.returncode == 1 and "not found" in proc.stderr, proc.stderr)
        proc = cli(project, "finish", "M5", "--status", "paused")
        check("finish rejects an unknown status", proc.returncode != 0, proc.stderr)


def check_graph_and_roadmap() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        before, between, after = "My own intro paragraph.", "A note between the list and the matrix.", "## My notes\nKeep this text."
        text = roadmap_text([spec("M1"), spec("M2", deps=("M1",))], before, between, after, matrix="stale")
        text = text.replace("| M2 | Milestone M2 | build | planned | M1 | - | 0/0 |",
                            "| M2 | My retitled M2 | build | planned | M1 | src/core | 9/9 |")
        roadmap = write_roadmap(vault, text)

        first = cli(project, "wp-check", "M1", "--write")
        once = roadmap.read_bytes()
        second = cli(project, "wp-check", "M1", "--write")
        check("wp-check --write succeeds", first.returncode == 0 and json.loads(first.stdout)["graph"] == "written", first.stderr)
        check("Mermaid graph is idempotent (identical bytes, reported unchanged)",
              second.returncode == 0 and roadmap.read_bytes() == once and json.loads(second.stdout)["graph"] == "unchanged",
              second.stdout)
        body = once.decode("utf-8")
        m1 = block_text(body, "M1")
        check("graph block sits between ### Graph and ### Log with nodes and edges",
              "flowchart TD" in m1 and "WP1 --> WP3" in m1 and "WP2 --> WP3" in m1
              and m1.index("### Graph") < m1.index(ctl.GRAPH_START) < m1.index(ctl.GRAPH_END) < m1.index("### Log"), m1)
        check("wp-check --write leaves the other milestone's graph alone", ctl.GRAPH_START not in block_text(body, "M2"))
        check("wp-check without --write leaves the file alone", cli(project, "wp-check", "M1").returncode == 0
              and roadmap.read_bytes() == once)

        run = cli(project, "roadmap", "--write")
        body = read(roadmap)
        check("roadmap --write preserves user prose, retitled rows, and scope cells",
              run.returncode == 0 and before in body and between in body and "## My notes\nKeep this text.\n" in body
              and "| M2 | My retitled M2 | build | planned | M1 | src/core |" in body, body)
        check("roadmap --write refreshes WPs cells and replaces the stale matrix",
              "| M1 | Milestone M1 | build | planned | - | - | 0/3 |" in body and "| M2 | My retitled M2 | build | planned | M1 | src/core | 0/3 |" in body
              and "stale" not in body, body)
        check("matrix marks the row's dependency with x",
              "| | M1 | M2 |\n|---|---|---|\n| M1 | . | . |\n| M2 | x | . |\n" in body, body)
        stable = roadmap.read_bytes()
        again = cli(project, "roadmap", "--write")
        check("roadmap --write is byte-identical on re-run", again.returncode == 0 and roadmap.read_bytes() == stable
              and json.loads(again.stdout)["written"] is False, again.stdout)
        cli(project, "wp-check", "M1", "--write")
        cli(project, "wp-check", "M2", "--write")
        stable = roadmap.read_bytes()
        cli(project, "wp-check", "M1", "--write")
        cli(project, "wp-check", "M2", "--write")
        cli(project, "roadmap", "--write")
        check("wp-check --write and roadmap --write converge on identical bytes", roadmap.read_bytes() == stable)
        plain = json.loads(cli(project, "roadmap").stdout)
        check("roadmap without --write reports and writes nothing",
              [m["id"] for m in plain["milestones"]] == ["M1", "M2"] and plain["next"]["id"] == "M1" and plain["problems"] == []
              and "commit" not in plain and roadmap.read_bytes() == stable, str(plain))


def check_new_dissect_mset() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        roadmap = vault / "ROADMAP.md"
        check("fresh vault has an empty list and matrix and no tasks/issues/milestones dirs",
              ctl.LIST_START in read(roadmap) and ctl.MATRIX_START in read(roadmap)
              and not any((vault / d).exists() for d in ("tasks", "issues", "milestones")))

        first = ok_json(cli(project, "new-m", "-m", "Build one"))
        fix = cli(project, "new-m", "--series", "fix", "-m", "Hotfix login")
        fix2 = ok_json(cli(project, "new-m", "--series", "fix", "--mtype", "perf", "-m", "Hotfix two"))
        second = ok_json(cli(project, "new-m", "-m", "Build two", "--depends-on", "M1"))
        piped = ok_json(cli(project, "new-m", "-m", "A | B"))
        long_one = ok_json(cli(project, "new-m", "-m", "L" * 150))
        audit = ok_json(cli(project, "new-m", "--mtype", "audit", "-m", "Audit it"))
        check("new-m allocates M1 in the normal series and writes into ROADMAP.md",
              first is not None and first["id"] == "M1" and first["path"] == "ROADMAP.md", str(first))
        check("new-m --series fix allocates M1000", fix.returncode == 0 and json.loads(fix.stdout)["id"] == "M1000",
              fix.stdout + fix.stderr)
        check("series allocate independently", fix2 and second and piped and long_one and audit
              and (fix2["id"], second["id"], piped["id"], long_one["id"], audit["id"]) == ("M1001", "M2", "M3", "M4", "M5"),
              str((fix2, second, piped, long_one, audit)))
        text = read(roadmap)
        check("new rows carry mtype, depends_on, and a sanitised title",
              "| M1 | Build one | build | planned | - | - | 0/0 |" in text
              and "| M1000 | Hotfix login | fix | planned | - | - | 0/0 |" in text
              and "| M1001 | Hotfix two | perf | planned | - | - | 0/0 |" in text
              and "| M2 | Build two | build | planned | M1 | - | 0/0 |" in text
              and "| M3 | A / B | build | planned | - | - | 0/0 |" in text
              and "| M5 | Audit it | audit | planned | - | - | 0/0 |" in text, text)
        check("new-m cuts titles to 120 characters", f"| M4 | {'L' * 120} | build" in text and "L" * 121 not in text)
        check("matrix lists every milestone in id order with x for dependencies",
              "| | M1 | M2 | M3 | M4 | M5 | M1000 | M1001 |" in text and "| M2 | x | . | . | . | . | . | . |" in text, text)
        check("new-m records created events and leaves the vault clean",
              events_of(vault).count('"type": "created"') == 7 and ctl.status(project)["count"] == 0,
              str(ctl.status(project)))

        before = roadmap.read_bytes()
        for label, args in (("series/mtype mismatch", ("--series", "fix", "--mtype", "audit")),
                            ("normal series with fix mtype", ("--mtype", "fix")),
                            ("unknown milestone dependency", ("--depends-on", "M77")),
                            ("malformed dependency", ("--depends-on", "bad"))):
            proc = cli(project, "new-m", *args, "-m", "Wrong")
            check(f"new-m rejects {label}", proc.returncode == 1 and roadmap.read_bytes() == before, proc.stderr)
        check("new-m rejects an unknown mtype", cli(project, "new-m", "--mtype", "bogus", "-m", "x").returncode != 0)
        proc = cli(project, "new-m", "-m", "   ")
        check("new-m rejects an empty title", proc.returncode == 1 and "must not be empty" in proc.stderr, proc.stderr)

        # dissect
        proc = cli(project, "wp-check", "M1")
        check("an undissected milestone fails wp-check", proc.returncode == 1 and "not dissected" in proc.stderr, proc.stderr)
        dissected = cli(project, "dissect", "M1")
        text = read(roadmap)
        block = block_text(text, "M1") if "<!-- M1:start -->" in text else ""
        check("dissect appends one block with WPs, Graph, and Log sections",
              dissected.returncode == 0 and "## M1 Build one\n### WPs\n" in block and "\n".join(ctl.WP_TABLE_HEADER) in block
              and "### Graph" in block and ctl.GRAPH_START in block and "### Log" in block and "dissected" in block.split("### Log")[1]
              and text.count("<!-- M1:start -->") == 1 and "<!-- M2:start -->" not in text, dissected.stderr + text)
        after_dissect = roadmap.read_bytes()
        dup = cli(project, "dissect", "M1")
        check("a duplicate dissect is an error and writes nothing",
              dup.returncode == 1 and "already dissected" in dup.stderr and roadmap.read_bytes() == after_dissect, dup.stderr)
        check("dissect rejects unknown and malformed ids", cli(project, "dissect", "M99").returncode == 1
              and cli(project, "dissect", "M01").returncode == 1)
        proc = cli(project, "wp-check", "M1")
        check("a dissected milestone without rows fails wp-check", proc.returncode == 1 and "no rows" in proc.stderr, proc.stderr)

        # fill the table and run M1 to completion
        header = "\n".join(ctl.WP_TABLE_HEADER) + "\n"
        filled = read(roadmap).replace(header, header + row("WP1") + "\n" + row("WP2", kind="review", depth="full", deps="WP1") + "\n", 1)
        write_roadmap(vault, filled)
        check("a filled table makes the milestone valid", errors_of(project, "M1") == [], str(errors_of(project, "M1")))
        cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "done")
        done = cli(project, "finish", "M1")
        check("finish closes the milestone", done.returncode == 0 and "| M1 | Build one | build | done | - | - | 2/2 |" in read(roadmap),
              done.stdout + done.stderr)

        # m-set
        start = cli(project, "m-set", "M2", "--status", "in-progress")
        check("m-set moves a milestone to in-progress", start.returncode == 0 and json.loads(start.stdout)["from"] == "planned"
              and "| M2 | Build two | build | in-progress | M1 | - |" in read(roadmap), start.stderr)
        cli(project, "dissect", "M2")
        blocked = cli(project, "m-set", "M2", "--status", "blocked")
        text = read(roadmap)
        check("m-set on a dissected milestone also logs in its block",
              blocked.returncode == 0 and " blocked" in block_text(text, "M2").split("### Log")[1], blocked.stderr)
        stable = roadmap.read_bytes()
        cli(project, "m-set", "M2", "--status", "blocked")
        check("m-set to the current status changes nothing", roadmap.read_bytes() == stable)
        for status in ("done", "dropped"):
            proc = cli(project, "m-set", "M2", "--status", status)
            check(f"m-set --status {status} is rejected by the parser", proc.returncode == 2 and "invalid choice" in proc.stderr
                  and roadmap.read_bytes() == stable, proc.stderr)
        proc = cli(project, "m-set", "M1", "--status", "planned")
        check("m-set rejects a closed milestone", proc.returncode == 1 and "already done" in proc.stderr, proc.stderr)
        proc = cli(project, "m-set", "M99", "--status", "planned")
        check("m-set rejects an unknown milestone", proc.returncode == 1 and "not found" in proc.stderr, proc.stderr)
        proc = cli(project, "finish", "M2", "--status", "dropped")
        check("finish --status dropped closes an undone milestone", proc.returncode == 0
              and "| M2 | Build two | build | dropped | M1 |" in read(roadmap), proc.stderr)
        stable = roadmap.read_bytes()
        cli(project, "roadmap", "--write")
        check("roadmap --write after a command run is a no-op", roadmap.read_bytes() == stable)
        check("the vault stays clean after every command", ctl.status(project)["count"] == 0, str(ctl.status(project)))


def check_malformed() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        roadmap = vault / "ROADMAP.md"
        seed = read(roadmap)
        seed_lines = len(seed.rstrip("\n").split("\n"))
        # label: (text, expected fragment, line number of the offending marker)
        cases = {
            "duplicate list marker": (seed + f"{ctl.LIST_START}\n", "duplicate", seed_lines + 1),
            "unclosed milestone block": (seed + "<!-- M1:start -->\n## M1 x\n", "never closed", seed_lines + 1),
            "end marker without start": (seed + "<!-- M2:end -->\n", "no matching start", seed_lines + 1),
            "zero-padded block marker": (seed + "<!-- M01:start -->\n", "not a milestone id", seed_lines + 1),
            "duplicate end marker": (seed + "<!-- M2:start -->\n<!-- M2:end -->\n<!-- M2:end -->\n", "duplicate",
                                     seed_lines + 3),
        }
        for label, (text, fragment, line) in cases.items():
            write_roadmap(vault, text)
            before = roadmap.read_bytes()
            for command in (("roadmap",), ("roadmap", "--write"), ("new-m", "-m", "Nope"), ("dissect", "M1"),
                            ("wp-set", "M1.WP1", "--status", "done"), ("m-set", "M1", "--status", "blocked"),
                            ("finish", "M1"), ("wp-check", "M1", "--write")):
                proc = cli(project, *command)
                check(f"{label}: `{' '.join(command)}` fails with the line number and writes nothing",
                      proc.returncode == 1 and "malformed" in proc.stderr and fragment in proc.stderr
                      and f"line {line}:" in proc.stderr and roadmap.read_bytes() == before,
                      f"rc={proc.returncode} {proc.stderr}")
            opened = json.loads(cli(project, "open").stdout)
            check(f"{label}: open reports roadmap_error instead of crashing", "malformed" in opened.get("roadmap_error", ""), str(opened))

        no_region = seed.replace(ctl.LIST_START, "").replace(ctl.LIST_END, "")
        write_roadmap(vault, no_region)
        proc = cli(project, "roadmap")
        check("a missing list region is reported", proc.returncode == 1 and "region" in proc.stderr, proc.stderr)

        bad_cells = seed.replace(ctl.LIST_END, "| M1 | only | three |\n" + ctl.LIST_END)
        write_roadmap(vault, bad_cells)
        proc = cli(project, "roadmap")
        check("a list row with the wrong cell count is reported with its line", proc.returncode == 1
              and "3 cells" in proc.stderr and "line " in proc.stderr, proc.stderr)

        harmless = seed + "<!-- note:start -->\nhello\n<!-- note:end -->\n"
        write_roadmap(vault, harmless)
        check("unrelated comment markers are ignored", cli(project, "roadmap").returncode == 0)

        orphan = roadmap_text([spec("M1", None)]) + "\n<!-- M7:start -->\n## M7 stray\n### WPs\n<!-- M7:end -->\n"
        write_roadmap(vault, orphan)
        report = json.loads(cli(project, "roadmap").stdout)
        proc = cli(project, "new-m", "-m", "Nope")
        check("a block without a list row is a reported problem that blocks new-m",
              any("M7" in p and "no row" in p for p in report["problems"]) and proc.returncode == 1
              and "cannot add a milestone" in proc.stderr, str(report) + proc.stderr)

        zero = roadmap_text([spec("M01", None)])
        write_roadmap(vault, zero)
        report = json.loads(cli(project, "roadmap").stdout)
        proc = cli(project, "new-m", "-m", "Nope")
        check("a zero-padded list id is a reported problem that blocks new-m",
              any("M01" in p for p in report["problems"]) and proc.returncode == 1, str(report) + proc.stderr)


LEGACY_ROADMAP = (
    "# Roadmap\n\nLegacy intro prose.\n\n<!-- roadmap:start -->\n```mermaid\nflowchart TD\n```\n<!-- roadmap:end -->\n\n"
    "## My notes\nKeep this text.\n"
)


def legacy_milestone(mid: str, slug: str, status: str, deps: str, dissected: str, scope: str, rows: list[str]) -> str:
    dep_list = ", ".join(f'"{d}"' for d in deps.split(",") if d)
    return (f"---\ntype: milestone\nid: {mid}\ntitle: Milestone {mid}\nstatus: {status}\nmtype: build\nparents: []\n"
            f"depends_on: [{dep_list}]\ndissected: {dissected}\ncreated: 2026-01-01T00:00\n---\n## Scope\n{scope}\n"
            f"## WPs\n{ctl.WP_TABLE_HEADER[0]}\n{ctl.WP_TABLE_HEADER[1]}\n" + "".join(r + "\n" for r in rows)
            + "## Graph\n<!-- graph:start -->\nold graph\n<!-- graph:end -->\n## User\nUser words in the milestone file.\n"
            "## Log\n- 2026-01-01T00:00 created\n")


def make_schema3_vault(project: Path, schema: str = "3") -> Path:
    vault = project / "project-vault"
    ctl._write_seed_files(vault, fresh=False)
    (vault / ".vault-schema").write_text(f"{schema}\n", encoding="utf-8")
    (vault / "events").mkdir()
    (vault / "events" / "events.jsonl").write_text('{"id": "E-000001"}\n', encoding="utf-8")
    (vault / "views").mkdir()
    (vault / "tasks").mkdir()
    (vault / "tasks" / "T-0001-keep.md").write_text("---\nid: T-0001\n---\nA task.\n", encoding="utf-8", newline="\n")
    (vault / "issues").mkdir()
    (vault / "issues" / "I-0001-keep.md").write_text("---\nid: I-0001\n---\nAn issue.\n", encoding="utf-8", newline="\n")
    (vault / "ROADMAP.md").write_text(LEGACY_ROADMAP, encoding="utf-8", newline="\n")
    milestones = vault / "milestones"
    milestones.mkdir()
    (milestones / "M1-first.md").write_text(legacy_milestone(
        "M1", "first", "in-progress", "", "yes", "src area",
        [row("WP1", status="done"), row("WP2", scope="src/b"), row("WP3", kind="review", depth="full", deps="WP1,WP2")]),
        encoding="utf-8", newline="\n")
    (milestones / "M2-second.md").write_text(legacy_milestone("M2", "second", "planned", "M1", "no", "", []),
                                             encoding="utf-8", newline="\n")
    ctl._write_manifest(vault)
    return vault


def snapshot(vault: Path, *names: str) -> dict[str, bytes]:
    return {str(p.relative_to(vault)): p.read_bytes() for name in names for p in sorted((vault / name).rglob("*")) if p.is_file()}


def check_migration() -> None:
    with workspace() as project, no_git_env() as plain:
        vault = make_schema3_vault(project)
        kept = snapshot(vault, "tasks", "issues", "events")
        legacy_first = read(vault / "milestones" / "M1-first.md")
        legacy_second = read(vault / "milestones" / "M2-second.md")
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        text = read(vault / "ROADMAP.md")
        archive = vault / "archive" / "schema3" / "milestones"
        check("schema 3 vault migrates to 4 on ensure", info.get("migrated") == "schema 4"
              and read(vault / ".vault-schema").strip() == "4" and not (vault / "milestones").exists(), str(info))
        check("schema 3 milestone files are archived unchanged",
              read(archive / "M1-first.md") == legacy_first and read(archive / "M2-second.md") == legacy_second)
        check("tasks, issues, and events are never touched", snapshot(vault, "tasks", "issues", "events") == kept)
        check("user prose around the old generated region survives and the old region is gone",
              "Legacy intro prose." in text and "## My notes\nKeep this text.\n" in text and "roadmap:start" not in text
              and "old graph" not in text, text)
        check("migrated list has one row per old milestone with refreshed WPs cells",
              "| M1 | Milestone M1 | build | in-progress | - | src area | 1/3 |" in text
              and "| M2 | Milestone M2 | build | planned | M1 | - | 0/0 |" in text, text)
        check("migrated matrix records the old dependency", "| M2 | x | . |" in text, text)
        check("only the dissected milestone gets a block, with a migration log line",
              "<!-- M1:start -->" in text and "<!-- M2:start -->" not in text
              and "migrated from archive/schema3/milestones/M1-first.md" in block_text(text, "M1")
              and "- 2026-01-01T00:00 created" in block_text(text, "M1")
              and row("WP1", status="done") in block_text(text, "M1"), text)
        proc = cli(project, "wp-check", "M1", env_extra=plain)
        check("the migrated milestone passes wp-check", proc.returncode == 0, proc.stdout + proc.stderr)
        stable = snapshot(vault, "archive", "tasks", "issues") | {"ROADMAP.md": (vault / "ROADMAP.md").read_bytes()}
        again = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        check("migration is idempotent and leaves the vault clean", "migrated" not in again and "migration" not in again
              and ctl.status(project)["count"] == 0 and read(vault / ".vault-schema").strip() == "4"
              and snapshot(vault, "archive", "tasks", "issues") | {"ROADMAP.md": (vault / "ROADMAP.md").read_bytes()} == stable,
              str(again))

    with workspace() as project, no_git_env() as plain:
        vault = make_schema3_vault(project)
        (vault / "Overview.md").write_text("# Project Overview\n\nMy uncommitted edit.\n", encoding="utf-8", newline="\n")
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        check("migration is deferred while the vault has uncommitted edits",
              info.get("migration") == "deferred: vault has uncommitted edits" and "migrated" not in info
              and read(vault / ".vault-schema").strip() == "3" and (vault / "milestones" / "M1-first.md").is_file()
              and read(vault / "ROADMAP.md") == LEGACY_ROADMAP, str(info))
        proc = cli(project, "wp-check", "M1", env_extra=plain)
        check("milestone commands explain the deferred migration", proc.returncode == 1 and "schema 3" in proc.stderr, proc.stderr)
        hook = cli(project, "session-start", env_extra=plain)
        context = json.loads(hook.stdout)["hookSpecificOutput"]["additionalContext"]
        check("session-start reports the deferred migration and no roadmap error",
              hook.returncode == 0 and "MIGRATION: deferred: vault has uncommitted edits" in context
              and "ROADMAP-ERROR" not in context and "OPEN:" not in context, context)
        cli(project, "commit", "--actor", "user", env_extra=plain)
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        check("migration runs once the vault is clean again", info.get("migrated") == "schema 4"
              and ctl.LIST_START in read(vault / "ROADMAP.md"), str(info))

    with workspace() as project, no_git_env() as plain:
        vault = make_schema3_vault(project)
        (vault / "archive" / "schema3" / "milestones").mkdir(parents=True)
        ctl._write_manifest(vault)
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        check("an existing archive target fails the migration without touching the vault",
              str(info.get("migration", "")).startswith("failed:") and "already exists" in info.get("migration", "")
              and read(vault / ".vault-schema").strip() == "3" and (vault / "milestones" / "M1-first.md").is_file()
              and read(vault / "ROADMAP.md") == LEGACY_ROADMAP, str(info))

    with workspace() as project, no_git_env() as plain:
        vault = project / "project-vault"
        ctl._write_seed_files(vault, fresh=False)
        (vault / ".vault-schema").write_text("2\n", encoding="utf-8")
        ctl._write_manifest(vault)
        check("seeding an existing vault does not add ROADMAP.md", not (vault / "ROADMAP.md").exists())
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        text = read(vault / "ROADMAP.md") if (vault / "ROADMAP.md").exists() else ""
        check("schema 2 vault migrates straight to 4 with a roadmap list and matrix",
              info.get("migrated") == "schema 4" and read(vault / ".vault-schema").strip() == "4"
              and ctl.LIST_START in text and ctl.MATRIX_START in text and not (vault / "milestones").exists(), str(info))
        check("a migrated empty roadmap accepts new milestones", (ok_json(cli(project, "new-m", "-m", "First")) or {}).get("id") == "M1")

    with workspace() as project, no_git_env() as plain:
        info = ok_json(cli(project, "ensure", env_extra=plain)) or {}
        vault = project / "project-vault"
        check("ensure on a new project creates a schema 4 vault with no legacy directories",
              info.get("state") == "no-git" and "migrated" not in info and read(vault / ".vault-schema").strip() == "4"
              and (vault / "ROADMAP.md").is_file() and not any((vault / d).exists() for d in ("tasks", "issues", "milestones"))
              and ctl.status(project)["count"] == 0, str(info))

    if shutil.which("git"):
        with workspace() as project:
            make_schema3_vault(project)
            info = ok_json(cli(project, "ensure")) or {}
            history = cli(project, "log", "-n", "10").stdout
            again = ok_json(cli(project, "ensure")) or {}
            check("git-backed vault migrates in one dedicated commit", info.get("state") == "standalone"
                  and info.get("migrated") == "schema 4" and history.count("claude(migrate): vault schema 4") == 1, str(info) + history)
            check("git-backed migration is idempotent and leaves the vault clean",
                  "migrated" not in again and cli(project, "log", "-n", "10").stdout.count("claude(migrate)") == 1
                  and json.loads(cli(project, "status").stdout)["count"] == 0, str(again))
    else:
        print("SKIP git-backed migration (git not on PATH)")


def hook_context(project: Path, kind: str, **kwargs) -> tuple[subprocess.CompletedProcess, str]:
    proc = cli(project, kind, **kwargs)
    try:
        payload = json.loads(proc.stdout)["hookSpecificOutput"]
        return proc, payload["additionalContext"]
    except (ValueError, KeyError):
        return proc, f"<unparseable: {proc.stdout!r} {proc.stderr!r}>"


def check_hooks_and_context() -> None:
    with workspace() as project, no_git_env() as plain:
        proc, context = hook_context(project, "session-start", env_extra=plain)
        check("session-start on a new project creates the vault and reports it",
              proc.returncode == 0 and context.startswith("VAULT: no-git | dirty=0 | active=0 | inbox=0")
              and "OPEN:" not in context and "unavailable" not in context, context)
        proc, context = hook_context(project, "session-start", env_extra=plain, stdin_text="")
        check("session-start tolerates empty stdin", proc.returncode == 0 and context.startswith("VAULT: no-git"), context)
        payload = json.dumps({"hook_event_name": "SessionStart", "cwd": str(project)})
        env = dict(os.environ, **plain)
        env.pop("CLAUDE_PROJECT_DIR", None)
        env.pop("CLAUDE_VAULT_DISABLE", None)
        raw = subprocess.run([sys.executable, "-B", str(CTL_PATH), "session-start"], input=payload, capture_output=True, text=True,
                             encoding="utf-8", timeout=CLI_TIMEOUT, env=env, cwd=str(project.parent))
        raw_context = json.loads(raw.stdout)["hookSpecificOutput"]["additionalContext"] if raw.returncode == 0 else raw.stderr
        check("session-start finds the project from the payload cwd", raw.returncode == 0 and raw_context.startswith("VAULT: no-git"),
              raw_context)
        proc, context = hook_context(project, "prompt-check", env_extra=plain)
        check("prompt-check on a clean vault", proc.returncode == 0 and context == "VAULT: clean", context)

        cli(project, "new-m", "-m", "Ship it")
        proc, context = hook_context(project, "session-start", env_extra=plain)
        check("session-start names the next milestone", "NEXT-M: M1 planned Ship it" in context and "M-ACTIVE" not in context
              and "OPEN:" not in context, context)
        cli(project, "m-set", "M1", "--status", "in-progress")
        proc, context = hook_context(project, "session-start", env_extra=plain)
        check("session-start lists an in-progress milestone as active and next",
              "active=1" in context and "M-ACTIVE: M1 in-progress Ship it" in context and "NEXT-M: M1 in-progress Ship it" in context
              and "OPEN:" not in context, context)
        (project / "project-vault" / "Overview.md").write_text("# Project Overview\n\nedited\n", encoding="utf-8", newline="\n")
        proc, context = hook_context(project, "prompt-check", env_extra=plain)
        check("prompt-check reports user edits", context.startswith("VAULT: dirty (1 files: Overview.md)"), context)
        proc, context = hook_context(project, "session-start", env_extra=plain)
        check("session-start lists dirty files", "dirty=1" in context and "DIRTY: Overview.md" in context, context)
        for kind in ("session-start", "prompt-check"):
            proc, context = hook_context(project, kind, env_extra={**plain, "CLAUDE_VAULT_DISABLE": "1"})
            check(f"{kind} honours CLAUDE_VAULT_DISABLE", proc.returncode == 0 and context == "VAULT: disabled", context)

    with workspace() as project, no_git_env() as plain:
        proc, context = hook_context(project, "prompt-check", env_extra=plain)
        check("prompt-check without a vault says so and exits 0", proc.returncode == 0 and "not initialized" in context, context)

    with workspace() as project:
        proc, context = hook_context(project, "session-start")
        check("session-start works with whatever git the host provides",
              proc.returncode == 0 and context.startswith("VAULT: ") and "unavailable" not in context.split("\n")[0]
              and "dirty=0" in context and "OPEN:" not in context, context)
        proc, context = hook_context(project, "prompt-check")
        check("prompt-check is clean right after session-start", context == "VAULT: clean", context)


def check_guards() -> None:
    with workspace() as project:
        (project / "project-vault").mkdir()
        vault = project / "project-vault"

        def vault_call(tool: str, tool_input: dict) -> bool:
            payload = {"hook_event_name": "PreToolUse", "agent_type": "vault-keeper", "tool_name": tool,
                       "tool_input": tool_input, "cwd": str(project)}
            return guard.evaluate_vault_call(payload, project)[0]

        def bash(command: str) -> bool:
            return vault_call("Bash", {"command": command})

        check("vault_guard allows ROADMAP.md and vault reads",
              vault_call("Write", {"file_path": str(vault / "ROADMAP.md")})
              and vault_call("Edit", {"file_path": str(vault / "ROADMAP.md")})
              and vault_call("Read", {"file_path": str(vault / "ROADMAP.md")})
              and vault_call("Glob", {"path": str(vault), "pattern": "*.md"}))
        check("vault_guard still denies paths outside the vault",
              not vault_call("Write", {"file_path": str(project / "ROADMAP.md")})
              and not vault_call("Write", {"file_path": str(vault / ".git" / "config")})
              and not vault_call("Edit", {"file_path": str(vault / ".." / "ROADMAP.md")}))
        base = "py -3 .claude/hooks/vault_ctl.py "
        allowed = ("status", "diff", "open", "log -n 5", "commit --actor claude -m \"Update roadmap\"",
                   "new-m -m \"Fix the thing\"", "new-m --series fix --mtype fix -m \"Hotfix login\"",
                   "new-m --depends-on M1,M2 -m \"Next build\"", "new-m --mtype audit -m \"Audit auth (v2)\"",
                   "dissect M3", "m-set M3 --status blocked", "wp-check M3 --write", "wp-check M3", "wp-ready M3",
                   "wp-set M3.WP1,M3.WP2 --status done", "roadmap --write", "roadmap", "finish M3",
                   "finish M3 --status dropped")
        check("vault_guard allows the schema 4 subcommands", all(bash(base + c) for c in allowed),
              str([c for c in allowed if not bash(base + c)]))
        removed = ("suggest", "queue", "tracker", "next-id", "log-event", "new --kind task -m \"x\"",
                   "new --kind milestone -m \"x\"", "new -m \"x\"", "ensure", "session-start", "prompt-check", "mystery M3")
        check("vault_guard denies removed and unknown subcommands", not any(bash(base + c) for c in removed),
              str([c for c in removed if bash(base + c)]))
        hostile = ("wp-set M3.WP1; rm -rf x --status done", "roadmap --project .", "roadmap --project=.", "roadmap --pro .",
                   "new-m -m \"a; b\"", "new-m -m \"a\" && echo x", "roadmap | cat", "new-m -m \"$(id)\"",
                   "new-m -m \"a`id`\"", "dissect M3 > out", "finish M3\nroadmap")
        check("vault_guard rejects metacharacters, --project, and multi-line commands", not any(bash(base + c) for c in hostile),
              str([c for c in hostile if bash(base + c)]))
        check("vault_guard only runs this project's controller", not bash("py -3 other/vault_ctl.py status")
              and not bash("py -3 .claude/hooks/other.py status") and not bash("python .claude/hooks/vault_ctl.py status"))
        check("vault_guard denies other tools", not vault_call("WebFetch", {"url": "http://x"}))

    state = None
    admitted = 0
    for _ in range(agent.VAULT_CALL_CAP):
        accepted, _reason, state = agent._evaluate_vault_call("VAULT OP: update\n", state)
        admitted += accepted
    accepted, reason, _ = agent._evaluate_vault_call("VAULT OP: update\n", state)
    check("agent_guard vault cap is 16", agent.VAULT_CALL_CAP == 16 and admitted == 16 and not accepted and "16" in reason,
          f"cap={agent.VAULT_CALL_CAP} admitted={admitted} {reason}")
    admit = ("sync", "roadmap", "plan", "wave", "finish", "update", "plan M3", "wave M3", "wave M12", "finish M3", "update M1",
             "sync M2", "roadmap M4")
    refused = [op for op in admit if not agent._evaluate_vault_call(f"Context line\nVAULT OP: {op}\nbody\n", None)[0]]
    check("agent_guard admits the documented VAULT OP forms", not refused, str(refused))
    reject = ("begin", "wave M3; rm", "wave M0", "wave M3 M4", "wave M3 extra", "wave M03", "wave m3", "wipe", "wave  M3 M4",
              "finish M3 && rm", "sync;", "")
    admitted_bad = [op for op in reject if agent._evaluate_vault_call(f"VAULT OP: {op}\n", None)[0]]
    check("agent_guard rejects begin, malformed ids, and trailing garbage", not admitted_bad, str(admitted_bad))
    check("agent_guard rejects a call without a header", not agent._evaluate_vault_call("no header here", None)[0]
          and not agent._evaluate_vault_call("please VAULT OP: sync", None)[0])


def main() -> int:
    started = time.monotonic()
    for scenario in (check_validation, check_ready_and_set, check_finish_rules, check_graph_and_roadmap,
                     check_new_dissect_mset, check_malformed, check_migration, check_hooks_and_context, check_guards):
        try:
            scenario()
        except Exception as exc:  # a crashed scenario is a failure, never a silent skip
            FAILURES.append(scenario.__name__)
            print(f"FAIL {scenario.__name__} crashed: {type(exc).__name__}: {exc}")
    print(f"elapsed: {time.monotonic() - started:.1f}s")
    print("RESULT: " + ("FAIL (" + ", ".join(FAILURES) + ")" if FAILURES else "PASS"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
