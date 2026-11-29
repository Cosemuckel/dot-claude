#!/usr/bin/env python3
"""Standalone checks for tools/kit_upgrade.py using synthetic temp-dir projects (stdlib only).

Run: py -3 claude/evals/kit_upgrade_check.py   (prints PASS/FAIL/SKIP lines; exit 0 when nothing failed)
Fixtures needing the frozen `.claude/` baseline (1.4.2) or git history (1.5.0 at commit dfca41b) are skipped
when those are unavailable. Real projects are never touched; backups go to a temp dir created per run.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
REPO = PKG.parent
sys.path.insert(0, str(PKG / "tools"))
import kit_upgrade  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" ({detail})" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def tree(root):
    root = Path(root)
    files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in root.rglob("*") if p.is_file()}
    dirs = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir()}
    return files, dirs


def always_loaded_chars(claude):
    """Same filter as structural_check.py: CLAUDE.md plus every rule without `paths:` frontmatter."""
    files = [claude / "CLAUDE.md"] + [p for p in sorted((claude / "rules").glob("*.md"))
                                      if not re.match(r"---\s*\npaths:", p.read_text(encoding="utf-8"))]
    return sum(len(p.read_text(encoding="utf-8")) for p in files)


CLOUD_FILES = {"cloud.json": b'{"enabled": false}\n', ".cloud/.gitignore": b"*\n",
               ".cloud/cache.json": b"{}", ".cloud/state.json": b'{"providers": {}}',
               ".cloud/usage.jsonl": b'{"ok":true}\n'}


def add_cloud_state(project):
    """User-owned cloud_infer config and state; the upgrader must never touch them."""
    for rel, data in CLOUD_FILES.items():
        path = project / ".claude" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def cloud_state_intact(project):
    return all((project / ".claude" / rel).is_file() and (project / ".claude" / rel).read_bytes() == data
               for rel, data in CLOUD_FILES.items())


def read_only_map(root):
    return {p.relative_to(root).as_posix(): not os.access(p, os.W_OK) for p in Path(root).rglob("*") if p.is_file()}


def make_tree_writable(root):
    for p in Path(root).rglob("*"):
        if p.is_file():
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)


def run(project, *argv, source=None):
    """Run the tool in-process with cwd=project; returns (exit code, stdout, stderr)."""
    cwd, out, err = os.getcwd(), io.StringIO(), io.StringIO()
    os.chdir(project)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = kit_upgrade.main(list(argv) + ["--source", str(source or SRC)])
    finally:
        os.chdir(cwd)
    return code, out.getvalue(), err.getvalue()


def copy_tree(src, dst):
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def add_customisations(project):
    claude = project / ".claude"
    (claude / "agents").mkdir(exist_ok=True)
    (claude / "agents" / "my-agent.md").write_text("custom agent\n")
    (claude / "rules").mkdir(exist_ok=True)
    (claude / "rules" / "zz-custom.md").write_text("custom rule\n")
    settings = json.loads((claude / "settings.json").read_text())
    settings.setdefault("permissions", {}).setdefault("allow", []).append("Bash(echo custom)")
    settings["hooks"].setdefault("PostToolUse", []).append(
        {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo", "args": ["custom-hook"]}]})
    settings["env"]["MAX_MCP_OUTPUT_TOKENS"] = "5000"
    settings["env"]["MY_VAR"] = "1"
    (claude / "settings.json").write_text(json.dumps(settings, indent=2))
    (project / "project-vault").mkdir(exist_ok=True)
    (project / "project-vault" / "note.md").write_text("vault note\n")


def assert_custom_preserved(project, label):
    claude = project / ".claude"
    settings = json.loads((claude / "settings.json").read_text())
    check(f"{label}: custom agent and rule kept",
          (claude / "agents" / "my-agent.md").read_text() == "custom agent\n"
          and (claude / "rules" / "zz-custom.md").read_text() == "custom rule\n")
    check(f"{label}: custom permission, hook and env kept",
          "Bash(echo custom)" in settings["permissions"]["allow"]
          and any(h.get("args") == ["custom-hook"] for g in settings["hooks"]["PostToolUse"] for h in g["hooks"])
          and settings["env"]["MY_VAR"] == "1")
    check(f"{label}: no roadmap guard hook or checker entry, no vault hooks or Bash entry",
          not any("roadmap_guard.py" in json.dumps(g) for g in settings["hooks"].get("PreToolUse", []))
          and "vault" not in json.dumps(settings["hooks"]) and "Bash(py -3 *roadmap_check.py *)" not in settings["permissions"]["allow"]
          and not any("vault" in entry for entry in settings["permissions"]["allow"]))
    check(f"{label}: colliding env value kept", settings["env"]["MAX_MCP_OUTPUT_TOKENS"] == "5000")
    check(f"{label}: kit file replaced", (claude / "CLAUDE.md").read_bytes() == (SRC / "CLAUDE.md").read_bytes())
    check(f"{label}: ledger version",
          json.loads((claude / ".kit-state.json").read_text())["kit_version"] == (SRC / "VERSION").read_text().strip())
    ledger = json.loads((claude / ".kit-state.json").read_text())
    check(f"{label}: ledger records kit 1.13.1 without a vault schema field",
          ledger["kit_version"] == "1.13.1" and "vault_schema_version" not in ledger
          and "docs/UPGRADE-1.13.0.md" in ledger["files"] and "hooks/vault_ctl.py" not in ledger["files"],
          {k: ledger.get(k) for k in ("kit_version", "vault_schema_version")})


def upgrade_fixture(label, project):
    add_customisations(project)
    outside_before = tree(project / "project-vault")
    before = tree(project)
    code, out, _ = run(project, "--check")
    check(f"{label}: --check changes nothing", code == 0 and tree(project) == before)
    plan = json.loads(out)
    check(f"{label}: --check reports collision and plan keys",
          all(k in plan for k in ("add", "replace", "keep", "conflict", "retire", "settings"))
          and any("MAX_MCP_OUTPUT_TOKENS" in c for c in plan["settings"]["collisions"]["files"]))
    return outside_before


def make_link(link, target, kind):
    """Create a directory symlink or a Windows junction at `link`; False when the platform or rights forbid it."""
    if kind == "junction":
        if sys.platform != "win32":
            return False
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        return done.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


def drop_link(link):
    """Remove a directory link without touching its target."""
    (os.rmdir if sys.platform == "win32" else os.unlink)(link)


def link_safety_checks(tmp):
    """Symlink/junction path-escape checks plus the locked-file rollback check."""
    snap = kit_upgrade.snapshot  # never follows links
    src3 = tmp / "src3"
    copy_tree(SRC, src3)
    with open(src3 / "rules" / "110-documentation.md", "a", newline="") as handle:
        handle.write("\nnext kit release\n")
    for kind in ("symlink", "junction"):
        base = tmp / f"links-{kind}"
        outside = base / "outside"
        outside.mkdir(parents=True)
        (outside / "s.txt").write_text("s")
        probe = base / "probe"
        if not make_link(probe, outside, kind):
            print(f"SKIP: {kind} escape checks ({kind} cannot be created here)")
            continue
        drop_link(probe)

        # tampered ledger entry routed through a linked parent directory
        p = base / "tamper"
        p.mkdir()
        run(p, "--apply")
        ledger_path = p / ".claude" / ".kit-state.json"
        ledger = json.loads(ledger_path.read_text())
        digest = hashlib.sha256(b"s").hexdigest()
        for key in ("rules/jl/s.txt", "../../outside/s.txt"):
            ledger["files"][key] = digest
        ledger_path.write_text(json.dumps(ledger, indent=1, sort_keys=True) + "\n")
        make_link(p / ".claude" / "rules" / "jl", outside, kind)
        outside_before, project_before = snap(outside), snap(p / ".claude")
        code, out, _ = run(p, "--apply")
        check(f"{kind}: tampered ledger entry via linked dir -> outside file intact, reported unsafe, exit 2",
              code == 2 and snap(outside) == outside_before and (outside / "s.txt").read_text() == "s"
              and "unsafe" in out and "rules/jl/s.txt" in out, out[-300:])
        after = snap(p / ".claude")
        project_before[0].pop(".kit-state.json"), after[0].pop(".kit-state.json")  # drops the `..` key by design
        check(f"{kind}: tampered ledger run leaves the rest of .claude unchanged", after == project_before)
        drop_link(p / ".claude" / "rules" / "jl")

        # add through a linked directory
        p = base / "add"
        (p / ".claude").mkdir(parents=True)
        add_target = base / "add-outside"
        add_target.mkdir()
        make_link(p / ".claude" / "agents", add_target, kind)
        code, out, _ = run(p, "--apply")
        check(f"{kind}: kit add through linked dir -> nothing written outside, reported unsafe, exit 2",
              code == 2 and snap(add_target) == ({}, set()) and "unsafe" in out, out[-300:])
        check(f"{kind}: files outside the linked dir are still installed",
              (p / ".claude" / "VERSION").is_file() and (p / ".claude" / "rules" / "110-documentation.md").is_file())
        drop_link(p / ".claude" / "agents")

        # replace through a linked directory
        p = base / "replace"
        p.mkdir()
        run(p, "--apply")
        moved = base / "replace-outside"
        shutil.move(str(p / ".claude" / "rules"), str(moved))
        make_link(p / ".claude" / "rules", moved, kind)
        moved_before = snap(moved)
        code, out, _ = run(p, "--apply", source=src3)
        check(f"{kind}: kit replace through linked dir -> outside copy unchanged, reported unsafe, exit 2",
              code == 2 and snap(moved) == moved_before and "unsafe" in out and "rules/110-documentation.md" in out, out[-300:])
        drop_link(p / ".claude" / "rules")

    # `.claude` itself may be a link (dotfile managers): upgrade works relative to its real path
    for kind in ("symlink", "junction"):
        base = tmp / f"claude-link-{kind}"
        real = base / "real-claude"
        real.mkdir(parents=True)
        p = base / "proj"
        p.mkdir()
        if not make_link(p / ".claude", real, kind):
            print(f"SKIP: .claude-as-{kind} check ({kind} cannot be created here)")
            continue
        code, out, _ = run(p, "--apply")
        check(f".claude as {kind}: upgrade installs into the real directory (exit 0)",
              code == 0 and (real / "VERSION").is_file() and (real / ".kit-state.json").is_file(), out[-300:])
        state = snap(real)
        code, out, _ = run(p, "--apply")
        check(f".claude as {kind}: second apply is a no-op", code == 0 and snap(real) == state and "No changes" in out)
        drop_link(p / ".claude")

    # an open handle on a to-be-retired file: the unlink fails, rollback must be idempotent
    probe_file = tmp / "delete-probe.txt"
    probe_file.write_text("x")
    with open(probe_file, "rb"):
        try:
            os.unlink(probe_file)
            deletable_while_open = True
        except OSError:
            deletable_while_open = False
    if deletable_while_open:
        print("SKIP: locked-file rollback check (this platform can delete open files)")
        return
    src4 = tmp / "src4"
    copy_tree(SRC, src4)
    locked_rel, freed_rel = "rules/110-documentation.md", "rules/120-dependencies.md"
    for rel in (locked_rel, freed_rel):
        (src4 / rel).unlink()
    p = tmp / "locked"
    p.mkdir()
    run(p, "--apply")
    before = tree(p)
    handle = open(p / ".claude" / locked_rel, "rb")
    try:
        code, out, err = run(p, "--apply", source=src4)
        check("locked file: apply fails loudly, tree restored exactly, no 'incomplete' rollback",
              code == 1 and "restored" in err and "incomplete" not in err and tree(p) == before, err[-300:])
    finally:
        handle.close()
    code, out, _ = run(p, "--apply", source=src4)
    check("locked file: retry after the handle is closed retires both files",
          code == 0 and not (p / ".claude" / locked_rel).exists() and not (p / ".claude" / freed_rel).exists(), out[-300:])


def main():
    global SRC
    tmp = Path(tempfile.mkdtemp(prefix="kit-upgrade-check-"))
    tempfile.tempdir = str(tmp / "tmp")  # backups land here, not in the real temp dir
    os.makedirs(tempfile.tempdir)
    try:
        SRC = tmp / "src"
        copy_tree(PKG, SRC)
        backups = tmp / "tmp" / "kit-upgrade-backups"

        # fresh project
        p = tmp / "fresh"
        p.mkdir()
        code, out, _ = run(p, "--check")
        check("fresh: --check changes nothing", code == 0 and not any(p.iterdir()))
        code, out, _ = run(p, "--apply")
        claude = p / ".claude"
        check("fresh: apply ok and ends with one new-session line",
              code == 0 and out.strip().splitlines()[-1] == kit_upgrade.NEW_SESSION_LINE
              and out.count("NEW Claude Code session") == 1)
        check("fresh: kit files and settings installed verbatim",
              (claude / "VERSION").read_bytes() == (SRC / "VERSION").read_bytes()
              and (claude / "settings.json").read_bytes() == (SRC / "settings.json").read_bytes())
        snap, nbackups = tree(p), len(list(backups.iterdir()))
        code, out, _ = run(p, "--apply")
        check("fresh: second apply is a no-op (exit 0, tree and backups unchanged)",
              code == 0 and tree(p) == snap and len(list(backups.iterdir())) == nbackups
              and "No changes" in out)

        # runtime/untracked state in the SOURCE package is never package content
        dirty = tmp / "src-dirty"
        copy_tree(SRC, dirty)
        (dirty / ".cloud").mkdir()
        (dirty / ".cloud" / "usage.jsonl").write_text('{"ok":true}\n', encoding="utf-8")
        (dirty / "hooks" / ".cloud").mkdir()
        (dirty / "hooks" / ".cloud" / "state.json").write_text("{}", encoding="utf-8")
        (dirty / "cloud.json").write_text('{"enabled": true}\n', encoding="utf-8")
        p = tmp / "dirty"
        p.mkdir()
        code, out, _ = run(p, "--check", source=dirty)
        check("source hygiene: stray .cloud/ and cloud.json in the source are neither added nor conflicts",
              code == 0 and "usage.jsonl" not in out and ".cloud" not in out and "cloud.json" not in out,
              f"exit {code}: {out[-300:]}")
        code, out, _ = run(p, "--apply", source=dirty)
        check("source hygiene: apply installs no .cloud/ or cloud.json",
              code == 0 and not (p / ".claude" / ".cloud").exists() and not (p / ".claude" / "cloud.json").exists()
              and not (p / ".claude" / "hooks" / ".cloud").exists(), f"exit {code}: {out[-300:]}")

        # 1.4.2 pristine install from the frozen baseline
        if (REPO / ".claude" / "VERSION").is_file() and (REPO / ".claude" / "VERSION").read_text().strip() == "1.4.2":
            p = tmp / "p142"
            copy_tree(REPO / ".claude", p / ".claude")
            vault_before = None
            upgrade_fixture("1.4.2", p)
            vault_before = tree(p / "project-vault")
            code, out, _ = run(p, "--apply")
            check("1.4.2: apply exit 0 (no file conflicts)", code == 0, out[-300:])
            assert_custom_preserved(p, "1.4.2")
            check("1.4.2: retired unmodified kit files removed, project-owned rule kept",
                  not (p / ".claude" / "rules" / "00-output-discipline.md").exists()
                  and (p / ".claude" / "rules" / "zz-custom.md").is_file())
            size = always_loaded_chars(p / ".claude")
            check("1.4.2: upgraded always-loaded context <= 12000", size <= 12000, str(size))
            check("1.4.2: project-vault untouched", tree(p / "project-vault") == vault_before)
            snap = tree(p)
            code, _, _ = run(p, "--apply")
            check("1.4.2: second apply is a no-op", code == 0 and tree(p) == snap)
        else:
            print("SKIP: 1.4.2 fixture (frozen .claude/ baseline not available)")

        # 1.5.0 install from git history, plus a modified kit file
        try:
            names = subprocess.check_output(["git", "-C", str(REPO), "ls-tree", "-r", "--name-only", "dfca41b",
                                             "claude/"], text=True, stderr=subprocess.DEVNULL,
                                            stdin=subprocess.DEVNULL).split()
            p = tmp / "p150"
            for name in names:
                dest = p / ".claude" / name[len("claude/"):]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(subprocess.check_output(["git", "-C", str(REPO), "show", f"dfca41b:{name}"], stdin=subprocess.DEVNULL))
        except (OSError, subprocess.CalledProcessError):
            names = None
            print("SKIP: 1.5.0 fixture (git history for dfca41b not available)")
        if names:
            twin = tmp / "p150-pristine"
            copy_tree(p, twin)
            retired_rel = "rules/160-environment.md"
            add_cloud_state(twin)
            check("1.5.0: fixture ships a rule the package retired",
                  (p / ".claude" / retired_rel).is_file() and retired_rel not in kit_upgrade.read_source(SRC)[1])
            upgrade_fixture("1.5.0", p)
            retired_modified = p / ".claude" / retired_rel
            retired_modified.write_text(retired_modified.read_text() + "\nlocal note\n")
            retired_modified_hash = hashlib.sha256(retired_modified.read_bytes()).hexdigest()
            retired_gone = ["rules/00-output-discipline.md", "rules/10-context-isolation.md", "rules/40-verification.md",
                            # retired by kit 1.9.0: the generic retirement path must remove them from older installs
                            "rules/100-reliability-security.md", "rules/150-git.md", "rules/26-investigation-and-audit.md",
                            "rules/28-project-vault.md", "rules/45-playbooks.md"]
            modified = p / ".claude" / "agents" / "micro-reader.md"
            modified.write_text(modified.read_text() + "\nlocal tweak\n")
            modified_hash = hashlib.sha256(modified.read_bytes()).hexdigest()
            vault_before = tree(p / "project-vault")
            code, out, _ = run(p, "--apply")
            patch = p / ".claude" / "upgrade-conflicts" / "agents" / "micro-reader.md.patch"
            check("1.5.0: modified kit file -> exit 2, live file kept, patch written",
                  code == 2 and hashlib.sha256(modified.read_bytes()).hexdigest() == modified_hash
                  and patch.is_file() and "local tweak" in patch.read_text() and "micro-reader.md" in out)
            assert_custom_preserved(p, "1.5.0")
            check("1.5.0: unmodified retired files removed, modified retired file kept untouched and reported",
                  all(not (p / ".claude" / r).exists() for r in retired_gone)
                  and hashlib.sha256(retired_modified.read_bytes()).hexdigest() == retired_modified_hash
                  and (p / ".claude" / "upgrade-conflicts" / f"{retired_rel}.patch").is_file()
                  and retired_rel in out and "retired" in out)
            check("1.5.0: project-vault untouched", tree(p / "project-vault") == vault_before)
            snap = tree(p)
            code, _, _ = run(p, "--apply")
            check("1.5.0: second apply changes nothing (conflicts still reported, exit 2)",
                  code == 2 and tree(p) == snap)

            # pristine twin: retirement plan, rollback with deletes in the journal, full apply, context size
            code, out, _ = run(twin, "--check")
            plan = json.loads(out)
            check("1.5.0 pristine: --check lists retired files",
                  plan["retire"]["count"] >= 20 and retired_rel in plan["retire"]["files"])
            before = tree(twin)
            for fail_at in (2, 25):
                def boom(done, fail_at=fail_at):
                    if done == fail_at:
                        raise OSError("injected fault")
                kit_upgrade.FAULT_HOOK = boom
                try:
                    code, _, err = run(twin, "--apply")
                finally:
                    kit_upgrade.FAULT_HOOK = None
                check(f"1.5.0 pristine: fault after op {fail_at} restores retired files exactly",
                      code == 1 and "restored" in err and tree(twin) == before, err[-200:])
            code, out, _ = run(twin, "--apply")
            check("1.5.0 pristine: apply exit 0, retired files gone",
                  code == 0 and not (twin / ".claude" / retired_rel).exists()
                  and not any((twin / ".claude" / r).exists() for r in retired_gone), out[-300:])
            size = always_loaded_chars(twin / ".claude")
            check("1.5.0 pristine: upgraded always-loaded context <= 12000", size <= 12000, str(size))
            ledger = json.loads((twin / ".claude" / ".kit-state.json").read_text())
            check("1.5.0 pristine: ledger no longer tracks retired files", retired_rel not in ledger["files"])
            snap = tree(twin)
            code, out, _ = run(twin, "--apply")
            check("1.5.0 pristine: second apply is a no-op", code == 0 and tree(twin) == snap and "No changes" in out)
            check("1.5.0 pristine: cloud.json and .cloud/ survived the upgrade", cloud_state_intact(twin))

        # 1.11.0 -> 1.12.0: the vault is retired; project-vault/ and ROADMAP.md are never touched
        old_commit = "7a6fc79"
        try:
            names = subprocess.check_output(["git", "-C", str(REPO), "ls-tree", "-r", "--name-only", old_commit, "claude/"],
                                            text=True, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL).split()
            assert any(n.endswith("hooks/vault_ctl.py") for n in names)
            kit_1110 = tmp / "kit-1110"
            for name in names:
                dest = kit_1110 / name[len("claude/"):]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(subprocess.check_output(["git", "-C", str(REPO), "show", f"{old_commit}:{name}"],
                                                         stdin=subprocess.DEVNULL))
        except (OSError, subprocess.CalledProcessError, AssertionError):
            names = None
            print("SKIP: 1.11.0 fixture (git history for 7a6fc79 not available)")
        if names:
            retired_vault = ["hooks/vault_ctl.py", "hooks/vault_guard.py", "agents/vault-keeper.md",
                             "skills/vault-protocol/SKILL.md", "docs/VAULT.md"]

            def install_1110(path, with_ledger):
                copy_tree(kit_1110, path / ".claude")
                (path / "project-vault").mkdir()
                (path / "project-vault" / "Roadmap-notes.md").write_text("vault note\n")
                (path / "ROADMAP.md").write_text("# Roadmap\n\nmine\n")
                if with_ledger:
                    baseline = json.loads((SRC / "evals" / "migrations" / "baseline-1.11.0.json").read_text())
                    (path / ".claude" / ".kit-state.json").write_text(json.dumps(
                        {"kit_version": "1.11.0", "vault_schema_version": 4, "files": baseline["files"]}))
                return tree(path / "project-vault"), (path / "ROADMAP.md").read_bytes()

            for label, with_ledger in (("1.11.0 ledger-less (bundled baseline)", False),
                                       ("1.11.0 with vault_schema_version ledger", True)):
                p = tmp / f"p1110-{int(with_ledger)}"
                p.mkdir()
                vault_state, roadmap_bytes = install_1110(p, with_ledger)
                claude = p / ".claude"
                settings_old = json.loads((claude / "settings.json").read_text())
                check(f"{label}: fixture really is the vault kit",
                      "vault" in json.dumps(settings_old["hooks"]) and all((claude / r).is_file() for r in retired_vault))
                code, out, _ = run(p, "--check")
                plan = json.loads(out)
                check(f"{label}: --check retires the five vault files",
                      code == 0 and all(r in plan["retire"]["files"] for r in retired_vault) and plan["conflict"]["count"] == 0, out[-300:])
                modified_keep = []
                kept_hashes = {}
                if with_ledger:
                    modified_keep = ["agents/vault-keeper.md", "docs/VAULT.md"]
                    for rel in modified_keep:
                        f = claude / rel
                        f.write_text(f.read_text() + "\nlocal note\n")
                        kept_hashes[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
                code, out, _ = run(p, "--apply")
                if with_ledger:
                    check(f"{label}: modified retired files kept untouched with a conflict patch, exit 2",
                          code == 2 and all((claude / rel).is_file()
                                            and hashlib.sha256((claude / rel).read_bytes()).hexdigest() == kept_hashes[rel]
                                            and (claude / "upgrade-conflicts" / f"{rel}.patch").is_file() for rel in modified_keep),
                          out[-300:])
                else:
                    check(f"{label}: apply exit 0", code == 0, out[-300:])
                gone = [r for r in retired_vault if r not in modified_keep]
                check(f"{label}: unmodified vault files removed", all(not (claude / r).exists() for r in gone))
                settings = json.loads((claude / "settings.json").read_text())
                check(f"{label}: settings lose vault and roadmap guard/checker entries",
                      "vault" not in json.dumps(settings["hooks"]) and not any("vault" in e for e in settings["permissions"]["allow"])
                      and not any("roadmap_guard.py" in json.dumps(g) for g in settings["hooks"].get("PreToolUse", []))
                      and "Bash(py -3 *roadmap_check.py *)" not in settings["permissions"]["allow"]
                      and len(settings["hooks"].get("SessionStart", [])) == 1
                      and "gortex_session_start.ps1" in json.dumps(settings["hooks"]["SessionStart"])
                      and "UserPromptSubmit" not in settings["hooks"],
                      json.dumps(settings["hooks"])[:300])
                check(f"{label}: emptied skills/vault-protocol directory removed, skills/ kept",
                      not (claude / "skills" / "vault-protocol").exists() and (claude / "skills").is_dir())
                ledger = json.loads((claude / ".kit-state.json").read_text())
                check(f"{label}: roadmap tooling retired, ledger is 1.13.1 without a vault schema field",
                      not any((claude / r).exists() for r in ("hooks/roadmap_guard.py", "tools/roadmap_check.py",
                                                              "agents/roadmap-writer.md"))
                      and (claude / "docs" / "UPGRADE-1.13.0.md").is_file()
                      and "vault_schema_version" not in ledger and ledger["kit_version"] == "1.13.1", str(ledger.get("kit_version")))
                check(f"{label}: project-vault/ and ROADMAP.md untouched",
                      tree(p / "project-vault") == vault_state and (p / "ROADMAP.md").read_bytes() == roadmap_bytes)
                snap = tree(p)
                code2, _, _ = run(p, "--apply")
                check(f"{label}: second apply changes nothing", code2 == code and tree(p) == snap)

            # a user file inside a retired skill directory keeps that directory
            p = tmp / "p1110-userfile"
            p.mkdir()
            install_1110(p, False)
            user_note = p / ".claude" / "skills" / "vault-protocol" / "my-notes.md"
            user_note.write_text("mine\n")
            code, out, _ = run(p, "--apply")
            check("1.11.0 user file in retired skill dir: dir and user file kept, kit file retired",
                  code == 0 and user_note.read_text() == "mine\n"
                  and not (p / ".claude" / "skills" / "vault-protocol" / "SKILL.md").exists(), out[-300:])

        # user-owned cloud.json and .cloud/ survive a content-changing upgrade of an installed kit
        nxt = tmp / "src-cloud"
        copy_tree(SRC, nxt)
        with open(nxt / "hooks" / "cloud_infer.py", "a", newline="") as handle:
            handle.write("\n# next kit release\n")
        p = tmp / "cloud"
        p.mkdir()
        run(p, "--apply")
        add_cloud_state(p)
        code, out, _ = run(p, "--apply", source=nxt)
        check("cloud: apply replaces the kit hook and leaves cloud.json and .cloud/ byte-identical",
              code == 0 and b"next kit release" in (p / ".claude" / "hooks" / "cloud_infer.py").read_bytes()
              and cloud_state_intact(p) and "cloud.json" not in out and ".cloud" not in out, out[-300:])
        size = always_loaded_chars(p / ".claude")
        check("cloud: upgraded always-loaded context <= 12000", size <= 12000, str(size))

        # user-owned cloud state is legitimate in an installed kit, but never in the package source
        def structural(kit_root):
            return subprocess.run([sys.executable, "-B", str(kit_root / "evals" / "structural_check.py")],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        done = structural(p / ".claude")
        check("cloud: installed kit's own structural_check passes with cloud.json and .cloud/ present",
              done.returncode == 0 and "PASS" in done.stdout and cloud_state_intact(p),
              (done.stdout + done.stderr)[-300:])
        source_copy = tmp / "pkgsrc" / "claude"
        copy_tree(SRC, source_copy)
        (source_copy / ".cloud").mkdir()
        (source_copy / ".cloud" / "usage.jsonl").write_text('{"ok":true}\n', encoding="utf-8")
        (source_copy / "cloud.json").write_text('{"enabled": true}\n', encoding="utf-8")
        done = structural(source_copy)
        check("cloud: package-source structural_check fails on stray .cloud/ and cloud.json",
              done.returncode != 0 and "runtime state" in done.stdout, (done.stdout + done.stderr)[-300:])

        # read-only destination files (Windows os.replace/unlink) are replaced, and rolled back exactly
        src2 = tmp / "src2"
        copy_tree(SRC, src2)
        for rel in ("hooks/agent_guard.py", "rules/110-documentation.md"):
            with open(src2 / rel, "a", newline="") as handle:
                handle.write("\n# next kit release\n" if rel.endswith(".py") else "\nnext kit release\n")
        p = tmp / "readonly"
        p.mkdir()
        run(p, "--apply")
        readonly_files = [p / ".claude" / "hooks" / "agent_guard.py", p / ".claude" / "rules" / "110-documentation.md"]
        for f in readonly_files:
            os.chmod(f, stat.S_IREAD)
        before, before_ro = tree(p), read_only_map(p)
        check("read-only fixture: files are read-only", all(before_ro[f.relative_to(p).as_posix()] for f in readonly_files))

        def boom_readonly(done):
            if done == 2:
                raise OSError("injected fault")
        kit_upgrade.FAULT_HOOK = boom_readonly
        try:
            code, _, err = run(p, "--apply", source=src2)
        finally:
            kit_upgrade.FAULT_HOOK = None
        check("read-only: injected failure rolls back to the exact tree (content and read-only bits)",
              code == 1 and "restored" in err and tree(p) == before and read_only_map(p) == before_ro, err[-200:])
        code, out, _ = run(p, "--apply", source=src2)
        check("read-only: apply replaces read-only files",
              code == 0 and all(b"next kit release" in f.read_bytes() for f in readonly_files), out[-300:])
        make_tree_writable(p)

        # malformed settings aborts before any change
        p = tmp / "badsettings"
        (p / ".claude").mkdir(parents=True)
        (p / ".claude" / "settings.json").write_text("{not json")
        (p / ".claude" / "CLAUDE.md").write_text("mine\n")
        before = tree(p)
        n = len(list(backups.iterdir()))
        results = [run(p, flag) for flag in ("--check", "--apply")]
        check("malformed settings: both modes abort with clear error, nothing changed, no backup made",
              all(c == 1 and "malformed" in e for c, _, e in results) and tree(p) == before
              and len(list(backups.iterdir())) == n)

        # interrupted apply is rolled back exactly
        for fail_at in (2, 60):
            p = tmp / f"fault{fail_at}"
            (p / ".claude" / "agents").mkdir(parents=True)
            (p / ".claude" / "agents" / "mine.md").write_text("mine\n")
            (p / ".claude" / "CLAUDE.md").write_text("project edited\n")
            (p / ".claude" / "settings.json").write_text(json.dumps({"env": {"X": "1"}}))
            before = tree(p)

            def boom(done, fail_at=fail_at):
                if done == fail_at:
                    raise OSError("injected fault")
            kit_upgrade.FAULT_HOOK = boom
            try:
                code, _, err = run(p, "--apply")
            finally:
                kit_upgrade.FAULT_HOOK = None
            check(f"fault after op {fail_at}: exit 1, tree restored exactly (hash compare)",
                  code == 1 and "restored" in err and tree(p) == before, err[-200:])
            code, _, _ = run(p, "--apply")
            check(f"fault after op {fail_at}: retry without fault succeeds",
                  code in (0, 2) and (p / ".claude" / "VERSION").is_file())

        # version refusals
        p = tmp / "future"
        (p / ".claude").mkdir(parents=True)
        (p / ".claude" / ".kit-state.json").write_text(json.dumps({"kit_version": "9.9.9", "files": {}}))
        before = tree(p)
        code, _, err = run(p, "--apply")
        check("future-version ledger refused, nothing changed", code == 1 and "newer" in err and tree(p) == before)
        (p / ".claude" / ".kit-state.json").write_text(json.dumps({"kit_version": "banana", "files": {}}))
        before = tree(p)
        code, _, err = run(p, "--apply")
        check("unknown-version ledger refused, nothing changed", code == 1 and "unknown" in err and tree(p) == before)
        old_src = tmp / "oldsrc"
        old_src.mkdir()
        (old_src / "VERSION").write_text("0.0.1\n")
        (p / ".claude" / ".kit-state.json").write_text(json.dumps({"kit_version": "1.0.0", "files": {}}))
        before = tree(p)
        code, _, err = run(p, "--apply", source=old_src)
        check("source older than installed refused, nothing changed", code == 1 and "newer" in err and tree(p) == before)

        # root .mcp.json: the exact legacy 1.13.0 roadmap entry is replaced silently; a customized entry stays a conflict
        p = tmp / "root-mcp-legacy"
        p.mkdir()
        run(p, "--apply")
        root_mcp = p / ".mcp.json"
        legacy_doc = {"mcpServers": {"gortex": {"command": "gortex", "args": ["mcp"]},
                                     "roadmap": kit_upgrade.LEGACY_ROADMAP_MCP_ENTRY}}
        root_mcp.write_text(json.dumps(legacy_doc, indent=2) + "\n")
        code, out, _ = run(p, "--apply")
        doc = json.loads(root_mcp.read_text())
        check("root mcp: legacy 1.13.0 roadmap entry replaced by the canonical entry, exit 0, other servers kept",
              code == 0 and doc["mcpServers"]["roadmap"] == kit_upgrade.ROADMAP_MCP_ENTRY
              and doc["mcpServers"]["gortex"] == legacy_doc["mcpServers"]["gortex"]
              and not (p / ".claude" / "upgrade-conflicts" / ".mcp.json.patch").exists(), out[-300:])
        snap = tree(p)
        code, out, _ = run(p, "--apply")
        check("root mcp: re-run after the legacy upgrade is a no-op",
              code == 0 and tree(p) == snap and "No changes" in out, out[-300:])

        p = tmp / "root-mcp-custom"
        p.mkdir()
        run(p, "--apply")
        custom = dict(kit_upgrade.ROADMAP_MCP_ENTRY, env={"ROADMAP_MCP_DB": "D:/roadmap/roadmap.db"})
        (p / ".mcp.json").write_text(json.dumps({"mcpServers": {"roadmap": custom}}, indent=2) + "\n")
        before_root = (p / ".mcp.json").read_bytes()
        code, out, _ = run(p, "--apply")
        check("root mcp: customized roadmap entry is a conflict: exit 2, live file untouched, patch written",
              code == 2 and (p / ".mcp.json").read_bytes() == before_root
              and (p / ".claude" / "upgrade-conflicts" / ".mcp.json.patch").is_file(), out[-300:])

        link_safety_checks(tmp)
    finally:
        make_tree_writable(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
    print("RESULT: " + ("PASS" if not FAILS else f"FAIL ({len(FAILS)}): " + "; ".join(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
