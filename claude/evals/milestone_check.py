#!/usr/bin/env python3
"""Standalone check for milestones / work packages (schema 3). Run: py -3 -B claude/evals/milestone_check.py

Covers hooks/vault_ctl.py (wp-check, wp-ready, wp-set, roadmap, finish, new --kind milestone, schema migration),
hooks/vault_guard.py (path and subcommand allowance) and hooks/agent_guard.py (vault-keeper cap and ops).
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
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
CTL_PATH = ROOT / "hooks" / "vault_ctl.py"
FAILURES: list[str] = []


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


def cli(project: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("CLAUDE_VAULT_DISABLE", None)
    env.pop("CLAUDE_PROJECT_DIR", None)
    return subprocess.run([sys.executable, "-B", str(CTL_PATH), "--project", str(project), *args], capture_output=True,
                          text=True, encoding="utf-8", timeout=60, env=env)


def row(wp: str, kind: str = "build", depth: str = "surface", deps: str = "-", scope: str = "src/a", calls: str = "2",
        status: str = "todo", title: str = "do the thing") -> str:
    return f"| {wp} | {title} | {kind} | {depth} | {deps} | {scope} | {calls} | {status} |"


def write_milestone(vault: Path, mid: str, rows: list[str], mtype: str = "build", deps: str = "", status: str = "planned",
                    slug: str = "x", parents: str = "") -> Path:
    path = vault / "milestones" / f"{mid}-{slug}.md"
    path.parent.mkdir(exist_ok=True)
    dep_list = ", ".join(f'"{d}"' for d in deps.split(",") if d)
    text = (f"---\ntype: milestone\nid: {mid}\ntitle: Milestone {mid}\nstatus: {status}\nmtype: {mtype}\n"
            f"parents: [{parents}]\ndepends_on: [{dep_list}]\ndissected: yes\ncreated: 2026-01-01T00:00\nstarted:\n"
            f"finished:\n---\n## Scope\n## WPs\n{ctl.WP_TABLE_HEADER}" + "\n".join(rows) + "\n## Graph\n## User\n## Log\n")
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def good_rows() -> list[str]:
    return [row("WP1", scope="src/a"), row("WP2", scope="src/b"),
            row("WP3", kind="review", depth="full", deps="WP1,WP2", scope="-")]


def errors_of(project: Path, mid: str) -> list[str]:
    return ctl.wp_check(project, mid, False)["errors"]


def has(errors: list[str], *fragments: str) -> bool:
    return any(all(f in e for f in fragments) for e in errors)


def check_validation() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        write_milestone(vault, "M1", good_rows())
        check("valid build milestone has no errors", errors_of(project, "M1") == [], str(errors_of(project, "M1")))

        for bad in ("M01", "m1", "M0", "X1"):
            proc = cli(project, "wp-check", bad)
            check(f"milestone id {bad!r} rejected", proc.returncode != 0 and "milestone id" in proc.stderr, proc.stderr)

        write_milestone(vault, "M2", [row("WP01"), row("WP0"), row("WP3", kind="review", depth="full", deps="WP01,WP0")])
        errs = errors_of(project, "M2")
        check("WP id format rejected", has(errs, "WP id 'WP01'") and has(errs, "WP id 'WP0'"), str(errs))

        (vault / "milestones" / "M3-wrong.md").write_text(
            (vault / "milestones" / "M1-x.md").read_text(encoding="utf-8").replace("id: M1", "id: M3"), encoding="utf-8")
        (vault / "milestones" / "M3-wrong.md").rename(vault / "milestones" / "M9-wrong.md")
        check("file name must start with id", has(errors_of(project, "M3"), "file name"), str(errors_of(project, "M3")))

    with workspace() as project:
        vault = fresh_vault(project)
        write_milestone(vault, "M5", good_rows(), mtype="fix")
        write_milestone(vault, "M1000", good_rows(), mtype="build")
        write_milestone(vault, "M1001", good_rows(), mtype="perf")
        write_milestone(vault, "M6", good_rows(), mtype="audit")
        check("normal series rejects fix mtype", has(errors_of(project, "M5"), "normal series"), str(errors_of(project, "M5")))
        check("fix series rejects build mtype", has(errors_of(project, "M1000"), "fix/perf series"),
              str(errors_of(project, "M1000")))
        check("fix series accepts perf", errors_of(project, "M1001") == [], str(errors_of(project, "M1001")))
        check("normal series accepts audit with a review/full WP", errors_of(project, "M6") == [],
              str(errors_of(project, "M6")))

    with workspace() as project:
        vault = fresh_vault(project)
        write_milestone(vault, "M1", [row("WP1", deps="WP3"), row("WP2", deps="WP1"),
                                      row("WP3", deps="WP2"), row("WP4", kind="review", depth="full", deps="WP1,WP2,WP3")])
        check("WP cycle detected", has(errors_of(project, "M1"), "WP dependency cycle"), str(errors_of(project, "M1")))
        proc = cli(project, "wp-check", "M1")
        check("wp-check exits non-zero with specific errors", proc.returncode == 1 and "cycle" in proc.stderr, proc.stderr)

        write_milestone(vault, "M2", good_rows(), deps="M3")
        write_milestone(vault, "M3", good_rows(), deps="M2")
        check("milestone cycle detected", has(errors_of(project, "M2"), "milestone dependency cycle"),
              str(errors_of(project, "M2")))
        write_milestone(vault, "M4", good_rows(), deps="M99")
        check("unknown milestone dependency detected", has(errors_of(project, "M4"), "unknown milestone M99"),
              str(errors_of(project, "M4")))

        write_milestone(vault, "M5", [row("WP1", deps="WP9"), row("WP2", deps="WP2"),
                                      row("WP3", kind="review", depth="full", deps="WP1,WP2")])
        errs = errors_of(project, "M5")
        check("unknown WP dependency detected", has(errs, "unknown WP WP9"), str(errs))
        check("self dependency detected", has(errs, "depends on itself"), str(errs))

        write_milestone(vault, "M6", [row("WP1", depth="full"), row("WP2", kind="review", depth="full", deps="WP1")])
        check("build WP must be depth surface", has(errors_of(project, "M6"), "build WP must have depth surface"),
              str(errors_of(project, "M6")))

        write_milestone(vault, "M7", [row("WP1"), row("WP2")])
        errs = errors_of(project, "M7")
        check("two sinks rejected", has(errs, "exactly one final WP"), str(errs))
        write_milestone(vault, "M8", [row("WP1"), row("WP2", kind="review", depth="surface", deps="WP1")])
        check("final WP must be review/full", has(errors_of(project, "M8"), "final WP must be kind review"),
              str(errors_of(project, "M8")))
        write_milestone(vault, "M9", [row("WP1"), row("WP2"), row("WP3", kind="review", depth="full", deps="WP1")])
        check("final review must reach every WP", has(errors_of(project, "M9"), "exactly one final WP"),
              str(errors_of(project, "M9")))
        write_milestone(vault, "M10", [row("WP1", kind="review", depth="surface"), row("WP2", kind="read")], mtype="audit")
        check("audit needs a review/full WP", has(errors_of(project, "M10"), "audit milestone needs"),
              str(errors_of(project, "M10")))

        write_milestone(vault, "M11", [row("WP1", calls="0"), row("WP2", calls="7", title="t" * 61),
                                       row("WP3", kind="review", depth="full", deps="WP1,WP2", status="started")])
        errs = errors_of(project, "M11")
        check("calls range, title length, and status enum enforced",
              has(errs, "calls '0'") and has(errs, "calls '7'") and has(errs, "title must be") and has(errs, "status 'started'"),
              str(errs))


def ready_ids(project: Path, mid: str) -> list[str]:
    proc = cli(project, "wp-ready", mid)
    return [item["wp"] for item in json.loads(proc.stdout)] if proc.returncode == 0 else [f"ERR {proc.stderr}"]


def check_ready_and_set() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        rows = [row("WP1", scope="src/a"), row("WP2", scope="src/b"), row("WP3", scope="src/a/deep"),
                row("WP4", scope="docs"), row("WP5", scope="-"),
                row("WP6", kind="review", depth="full", deps="WP1,WP2,WP3,WP4,WP5", scope="-")]
        write_milestone(vault, "M1", rows)
        ctl._write_manifest(vault)
        # WP3 overlaps WP1 by prefix, WP5 has no scope (runs alone), WP6 waits on dependencies.
        check("wp-ready filters scope overlap, empty scope, and unmet deps", ready_ids(project, "M1") == ["WP1", "WP2", "WP4"],
              str(ready_ids(project, "M1")))

        proc = cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "running")
        check("wp-set accepts comma-separated ids", proc.returncode == 0 and len(json.loads(proc.stdout)["changed"]) == 2,
              proc.stdout + proc.stderr)
        text = (vault / "milestones" / "M1-x.md").read_text(encoding="utf-8")
        check("wp-set writes row status, flips planned to in-progress, and logs",
              "| WP1 | do the thing | build | surface | - | src/a | 2 | running |" in text and "status: in-progress" in text
              and "WP1 running" in text, text)
        check("running WPs block overlapping and empty-scope candidates", ready_ids(project, "M1") == ["WP4"],
              str(ready_ids(project, "M1")))

        cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "done")
        check("finished WPs release scope", ready_ids(project, "M1") == ["WP3", "WP4"], str(ready_ids(project, "M1")))
        cli(project, "wp-set", "M1.WP3,M1.WP4", "--status", "done")
        check("empty-scope WP alone", ready_ids(project, "M1") == ["WP5"], str(ready_ids(project, "M1")))
        cli(project, "wp-set", "M1.WP5", "--status", "done")
        check("review WP ready once every dependency is done", ready_ids(project, "M1") == ["WP6"], str(ready_ids(project, "M1")))

        bad = cli(project, "wp-set", "M1.WP9", "--status", "done")
        check("wp-set rejects an unknown WP", bad.returncode == 1 and "WP9" in bad.stderr, bad.stderr)
        bad = cli(project, "wp-set", "M1WP1", "--status", "done")
        check("wp-set rejects a malformed id", bad.returncode == 1 and "M<n>.WP<k>" in bad.stderr, bad.stderr)
        bad = cli(project, "wp-set", "M1.WP1", "--status", "finished")
        check("wp-set rejects an unknown status", bad.returncode != 0, bad.stderr)
        events = (vault / "events" / "events.jsonl").read_text(encoding="utf-8")
        check("wp-set appends wp-status events", '"entity": "M1.WP1"' in events and '"type": "wp-status"' in events, events)

        blocked = cli(project, "finish", "M1")
        check("finish refuses while the final review WP is open", blocked.returncode == 1 and "WPs are open" in blocked.stderr,
              blocked.stderr)

    with workspace() as project:
        vault = fresh_vault(project)
        write_milestone(vault, "M1", [row("WP1", scope="a"), row("WP2", scope="b"),
                                      row("WP3", kind="review", depth="full", deps="WP1,WP2")])
        write_milestone(vault, "M2", good_rows(), deps="M1")
        proc = cli(project, "wp-ready", "M2")
        check("wp-ready is empty while a milestone dependency is open", proc.returncode == 0 and json.loads(proc.stdout) == [],
              proc.stdout + proc.stderr)
        opened = json.loads(cli(project, "open").stdout)
        check("open reports the next startable milestone", opened.get("next_milestone", {}).get("id") == "M1", str(opened))


def check_graph_and_roadmap() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        path = write_milestone(vault, "M1", good_rows())
        ctl._write_manifest(vault)
        first = cli(project, "wp-check", "M1", "--write")
        once = path.read_bytes()
        second = cli(project, "wp-check", "M1", "--write")
        check("wp-check --write succeeds", first.returncode == 0 and json.loads(first.stdout)["graph"] == "written", first.stderr)
        check("Mermaid graph is idempotent (identical bytes, reported unchanged)",
              second.returncode == 0 and path.read_bytes() == once and json.loads(second.stdout)["graph"] == "unchanged",
              second.stdout)
        text = once.decode("utf-8")
        check("graph block has nodes and edges in the Graph section",
              "flowchart TD" in text and "WP1 --> WP3" in text and "WP2 --> WP3" in text and ctl.GRAPH_START in text
              and text.index("## Graph") < text.index(ctl.GRAPH_START) < text.index("## User"), text)
        check("wp-check without --write leaves the file alone", (cli(project, "wp-check", "M1").returncode == 0
                                                                 and path.read_bytes() == once))

        write_milestone(vault, "M2", good_rows(), deps="M1")
        prose_before, prose_after = "My own intro paragraph.\n", "\n## My notes\nKeep this text.\n"
        roadmap = vault / "ROADMAP.md"
        roadmap.write_text(f"# Roadmap\n\n{prose_before}\n{ctl.ROADMAP_START}\nstale\n{ctl.ROADMAP_END}\n{prose_after}",
                           encoding="utf-8", newline="\n")
        ctl._write_manifest(vault)
        run = cli(project, "roadmap", "--write")
        body = roadmap.read_text(encoding="utf-8")
        check("roadmap --write regenerates only the marked block",
              run.returncode == 0 and prose_before in body and "## My notes\nKeep this text.\n" in body and "stale" not in body
              and "M1 --> M2" in body and "| id | title | mtype | status | deps | WPs | sources |" in body
              and "| 0/3 |" in body, body)
        again = cli(project, "roadmap", "--write")
        check("roadmap is idempotent", again.returncode == 0 and roadmap.read_text(encoding="utf-8") == body
              and json.loads(again.stdout)["written"] is False, again.stdout)
        plain = json.loads(cli(project, "roadmap").stdout)
        check("roadmap without --write reports and writes nothing",
              [m["id"] for m in plain["milestones"]] == ["M1", "M2"] and plain["next"]["id"] == "M1"
              and "commit" not in plain, str(plain))


def check_new_and_finish() -> None:
    with workspace() as project:
        vault = fresh_vault(project)
        task = json.loads(cli(project, "new", "--kind", "task", "-m", "Parent task").stdout)
        check("new task still works", task["id"] == "T-0001", str(task))
        fix = cli(project, "new", "--kind", "milestone", "--series", "fix", "-m", "Hotfix login")
        check("new --kind milestone --series fix allocates M1000", fix.returncode == 0 and json.loads(fix.stdout)["id"] == "M1000",
              fix.stdout + fix.stderr)
        fix_info = json.loads(fix.stdout)
        fix2 = json.loads(cli(project, "new", "--kind", "milestone", "--series", "fix", "-m", "Hotfix two").stdout)
        first = json.loads(cli(project, "new", "--kind", "milestone", "-m", "Build one", "--parent", "T-0001").stdout)
        second = json.loads(cli(project, "new", "--kind", "milestone", "-m", "Build two", "--parent", "T-0001",
                                "--depends-on", "M1").stdout)
        check("series allocate independently", (fix2["id"], first["id"], second["id"]) == ("M1001", "M1", "M2"),
              str((fix2, first, second)))
        check("milestone file has the expected layout",
              (vault / first["path"]).read_text(encoding="utf-8").startswith("---\ntype: milestone\nid: M1\n")
              and "depends_on: [\"M1\"]" in (vault / second["path"]).read_text(encoding="utf-8")
              and "mtype: fix" in (vault / fix_info["path"]).read_text(encoding="utf-8"))
        task_text = (vault / "tasks" / "T-0001-parent-task.md").read_text(encoding="utf-8")
        check("parent ## Children links the milestones", "- [[M1-build-one]]" in task_text and "- [[M2-build-two]]" in task_text,
              task_text)
        bad = cli(project, "new", "--kind", "milestone", "--series", "fix", "--mtype", "audit", "-m", "Wrong")
        check("series/mtype mismatch rejected", bad.returncode == 1 and "--mtype" in bad.stderr, bad.stderr)
        bad = cli(project, "new", "--kind", "milestone", "-m", "Needs dep", "--depends-on", "M77")
        check("unknown milestone dependency rejected", bad.returncode == 1 and "M77" in bad.stderr, bad.stderr)

        # Fill the two build milestones with valid tables and run them to completion.
        for mid, path_key in (("M1", first["path"]), ("M2", second["path"])):
            file = vault / path_key
            text = file.read_text(encoding="utf-8").replace(
                ctl.WP_TABLE_HEADER, ctl.WP_TABLE_HEADER + row("WP1") + "\n" + row("WP2", kind="review", depth="full", deps="WP1") + "\n")
            file.write_text(text, encoding="utf-8", newline="\n")
        ctl._write_manifest(vault)
        check("created milestone becomes valid once rows are filled", errors_of(project, "M1") == [], str(errors_of(project, "M1")))
        cli(project, "wp-set", "M1.WP1,M1.WP2", "--status", "done")
        done1 = cli(project, "finish", "M1")
        check("finish closes the milestone", done1.returncode == 0 and "status: done" in (vault / first["path"]).read_text(encoding="utf-8"),
              done1.stdout + done1.stderr)
        check("parent stays open while a sibling milestone is open",
              json.loads(done1.stdout)["parents_done"] == [] and "status: in-progress" in
              (vault / "tasks" / "T-0001-parent-task.md").read_text(encoding="utf-8"))
        cli(project, "wp-set", "M2.WP1,M2.WP2", "--status", "done")
        done2 = cli(project, "finish", "M2")
        parent = (vault / "tasks" / "T-0001-parent-task.md").read_text(encoding="utf-8")
        check("parent becomes done when all its milestones are done",
              json.loads(done2.stdout)["parents_done"] == ["T-0001"] and "status: done" in parent, done2.stdout + parent)
        check("roadmap block reflects finished milestones", "| done |" in (vault / "ROADMAP.md").read_text(encoding="utf-8"))


def check_migration() -> None:
    with workspace() as project:
        vault = project / "project-vault"
        ctl._write_seed_files(vault, fresh=False)
        (vault / ".vault-schema").write_text("2\n", encoding="utf-8")
        for folder in ("events", "views"):
            (vault / folder).mkdir()
        ctl._write_manifest(vault)
        check("seeding an existing vault does not add ROADMAP.md", not (vault / "ROADMAP.md").exists())
        saved_path = os.environ.get("PATH", "")
        with workspace() as no_git_bin:
            os.environ["PATH"] = str(no_git_bin)  # plain vault: manifest-based change detection
            try:
                info = ctl.ensure(project)
                again = ctl.ensure(project)
            finally:
                os.environ["PATH"] = saved_path
        check("schema 2 vault migrates to 3",
              info.get("migrated") == "schema 3" and (vault / ".vault-schema").read_text(encoding="utf-8").strip() == "3"
              and (vault / "milestones").is_dir() and (vault / "ROADMAP.md").is_file()
              and ctl.ROADMAP_START in (vault / "ROADMAP.md").read_text(encoding="utf-8"), str(info))
        check("migration runs once and leaves the vault clean", "migrated" not in again and ctl.status(project)["count"] == 0,
              str(again))
    with workspace() as project:
        vault = fresh_vault(project)
        check("fresh vault is born at schema 3 with ROADMAP.md and milestones/",
              (vault / ".vault-schema").read_text(encoding="utf-8").strip() == "3" and (vault / "ROADMAP.md").is_file()
              and (vault / "milestones").is_dir())


def check_guards() -> None:
    with workspace() as project:
        (project / "project-vault").mkdir()

        def vault_call(tool: str, tool_input: dict) -> bool:
            payload = {"hook_event_name": "PreToolUse", "agent_type": "vault-keeper", "tool_name": tool,
                       "tool_input": tool_input, "cwd": str(project)}
            return guard.evaluate_vault_call(payload, project)[0]

        vault = project / "project-vault"
        check("vault_guard allows milestone and roadmap paths",
              vault_call("Write", {"file_path": str(vault / "milestones" / "M3-x.md")})
              and vault_call("Edit", {"file_path": str(vault / "ROADMAP.md")})
              and vault_call("Read", {"file_path": str(vault / "milestones" / "M3-x.md")})
              and vault_call("Glob", {"path": str(vault / "milestones"), "pattern": "M*.md"}))
        check("vault_guard still denies paths outside the vault",
              not vault_call("Write", {"file_path": str(project / "ROADMAP.md")})
              and not vault_call("Write", {"file_path": str(vault / ".git" / "config")}))
        base = "py -3 .claude/hooks/vault_ctl.py "
        allowed = ("wp-check M3 --write", "wp-check M3", "wp-ready M3", "wp-set M3.WP1,M3.WP2 --status done",
                   "roadmap --write", "roadmap", "finish M3", "finish M3 --status dropped",
                   "new --kind milestone --series fix -m \"Fix the thing\"",
                   "new --kind milestone --parent T-0004 --depends-on M2,M3 -m \"Next build\"")
        check("vault_guard allows the new subcommands", all(vault_call("Bash", {"command": base + c}) for c in allowed),
              str([c for c in allowed if not vault_call("Bash", {"command": base + c})]))
        check("vault_guard still rejects metacharacters and --project",
              not vault_call("Bash", {"command": base + "wp-set M3.WP1; rm -rf x --status done"})
              and not vault_call("Bash", {"command": base + "roadmap --project ."})
              and not vault_call("Bash", {"command": base + "mystery M3"}))

    state = None
    admitted = 0
    for _ in range(agent.VAULT_CALL_CAP):
        ok, _reason, state = agent._evaluate_vault_call("VAULT OP: update\n", state)
        admitted += ok
    ok, reason, _ = agent._evaluate_vault_call("VAULT OP: update\n", state)
    check("agent_guard vault cap is 16", agent.VAULT_CALL_CAP == 16 and admitted == 16 and not ok and "16" in reason,
          f"cap={agent.VAULT_CALL_CAP} admitted={admitted} {reason}")
    for op in ("sync", "begin", "update", "finish", "roadmap", "plan", "wave"):
        check(f"agent_guard admits VAULT OP: {op}", agent._evaluate_vault_call(f"VAULT OP: {op}\nbody\n", None)[0])
    check("agent_guard rejects an unknown vault op", not agent._evaluate_vault_call("VAULT OP: wipe\n", None)[0]
          and not agent._evaluate_vault_call("no header here", None)[0])


def main() -> int:
    for scenario in (check_validation, check_ready_and_set, check_graph_and_roadmap, check_new_and_finish, check_migration,
                     check_guards):
        try:
            scenario()
        except Exception as exc:  # a crashed scenario is a failure, never a silent skip
            FAILURES.append(scenario.__name__)
            print(f"FAIL {scenario.__name__} crashed: {type(exc).__name__}: {exc}")
    print("RESULT: " + ("FAIL (" + ", ".join(FAILURES) + ")" if FAILURES else "PASS"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
