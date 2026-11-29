#!/usr/bin/env python3
"""Safe installer/upgrader for the .claude kit (stdlib only).

Run from the target project root; the source is the kit package that contains this tool
(override with --source for tests):

    py -3 <kit>/tools/kit_upgrade.py --check    # print a bounded JSON plan, change nothing
    py -3 <kit>/tools/kit_upgrade.py --apply    # backup, journaled apply, rollback on failure

Ownership model. `.claude/.kit-state.json` records per-file CRLF-normalised sha256 baselines of what the
kit last wrote. Without a ledger, a file is treated as unmodified when it matches a bundled release
baseline (`evals/migrations/baseline-*.json`). Per kit file:
  missing                      -> add
  identical to new             -> keep (up to date)
  equals recorded baseline     -> replace
  anything else (modified)     -> conflict: live file kept, unified diff in .claude/upgrade-conflicts/
A file the installed baseline records as kit-owned that the new package no longer ships is retired
(deleted, journaled, in the backup) when unmodified, else kept and reported as a conflict. Files the baseline
never recorded (project-owned) are never touched or deleted. `settings.json` is merged by key (three-way
against the previous kit settings when known): project entries are preserved, missing kit entries are
added, differing project values are reported as collisions and kept. `project-vault/` (from earlier kit
versions) and the project's ROADMAP.md are never touched; old ledgers that still carry a
`vault_schema_version` field are read normally and the field is dropped on the next write.

Path safety. Every read or mutation under `.claude` goes through `unsafe_reason`: the key must be a plain relative
path, no component below `.claude` (leaf included) may be a symlink or Windows junction, and the real path must stay
inside realpath(`.claude`) (`.claude` itself may be a link). Offending entries are reported as `unsafe` and skipped.

Exit codes: 0 ok, 1 error (apply rolled back), 2 file conflicts or unsafe entries reported (rest applied).
"""
import argparse
import copy
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

LEDGER = ".kit-state.json"
CONFLICT_DIR = "upgrade-conflicts"
# Source-side runtime/untracked state that is never package content: `.cloud/` at any depth and `cloud.json`.
SOURCE_SKIP_DIRS = {".cloud"}
SOURCE_SKIP_FILES = {"cloud.json"}
SKIP_DIRS = {"__pycache__", CONFLICT_DIR, ".git"}
LIST_LIMIT = 50
MISSING = object()
# Test seam: called with the number of completed journaled operations; may raise to simulate a crash.
FAULT_HOOK = None

NEW_SESSION_LINE = ("Start a NEW Claude Code session in this project to load the upgraded hooks, agents and "
                    "settings; a session already running (including in the desktop app) keeps the old configuration.")


class UpgradeError(Exception):
    pass


def sha(data):
    """sha256 over content with CRLF normalised, so autocrlf checkouts hash identically."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_link(path):
    """True for a symlink or (Windows) junction/reparse point. Fails closed on unexpected OS errors."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return sys.platform == "win32" and bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def unsafe_reason(claude, rel):
    """Why `<claude>/<rel>` must not be read or mutated, or None when it is safe.

    Single choke point for every path the tool touches under `.claude`: the key must be a plain relative path,
    no component below `.claude` (leaf included) may be a symlink/junction, and the real path must stay inside
    realpath(.claude). `.claude` itself may be a link (dotfile managers): containment is relative to its realpath.
    """
    parts = Path(rel).parts if isinstance(rel, str) else ()
    if (not parts or Path(rel).is_absolute() or os.path.splitdrive(rel)[0] or ".." in parts
            or any(p in (".", "") for p in parts)):
        return f"{rel!r} is not a plain relative path"
    current = Path(claude)
    for part in parts:
        current = current / part
        if is_link(current):
            return f"{rel} passes through a symlink/junction ({part})"
    root = os.path.normcase(os.path.realpath(claude))
    real = os.path.normcase(os.path.realpath(Path(claude) / rel))
    try:
        inside = os.path.commonpath([root, real]) == root and real != root
    except ValueError:
        inside = False
    return None if inside else f"{rel} resolves outside .claude"


def iter_tree(root):
    """Yield (rel, kind, path) for dirs, files and links under `root`; never descends into a link."""
    stack = [Path(root)]
    while stack:
        with os.scandir(stack.pop()) as entries:
            ordered = sorted(entries, key=lambda e: e.name)
        for entry in ordered:
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            if is_link(path):
                yield rel, "link", path
            elif entry.is_dir(follow_symlinks=False):
                yield rel, "dir", path
                stack.append(path)
            else:
                yield rel, "file", path


def parse_version(text):
    if not isinstance(text, str) or not re.fullmatch(r"\d+(\.\d+){1,3}", text.strip()):
        raise UpgradeError(f"unknown kit version {text!r}; refusing to guess")
    return tuple(int(p) for p in text.strip().split("."))


# Claude Code reads only the project-root .mcp.json, so the kit merges the roadmap registration there (never into
# .claude/). Plan and journal keys prefixed with ROOT_PREFIX address a project-root file, others are relative to .claude.
ROOT_MCP = ".mcp.json"
ROOT_PREFIX = "project:"
ROOT_FILES = (ROOT_MCP,)
ROADMAP_MCP_ENTRY = {"command": "py", "args": ["-3", ".claude/mcp/roadmap_mcp/mcp/server.py"],
                     "env": {"ROADMAP_MCP_DB": "roadmap.db"}}
# The 1.13.0 root entry used ${CLAUDE_PROJECT_DIR} (which Claude Code does not expand); it is replaced silently, not a conflict.
LEGACY_ROADMAP_MCP_ENTRY = {"command": "py", "args": ["-3", "${CLAUDE_PROJECT_DIR}/.claude/mcp/roadmap_mcp/mcp/server.py"],
                            "env": {"ROADMAP_MCP_DB": "${CLAUDE_PROJECT_DIR}/roadmap.db"}}


def load_json(path, what):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"{what} {path} is unreadable or malformed JSON ({exc}); nothing was changed") from exc


# ---------------------------------------------------------------- source / baselines

def read_source(source):
    if not (source / "VERSION").is_file():
        raise UpgradeError(f"source {source} is not a kit package (no VERSION file)")
    files = {}
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in SOURCE_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")) or name in SOURCE_SKIP_FILES:
                continue
            full = Path(dirpath) / name
            rel = full.relative_to(source).as_posix()
            if rel not in (LEDGER, "settings.json"):
                files[rel] = full.read_bytes()
    version = (source / "VERSION").read_text(encoding="utf-8").strip()
    parse_version(version)
    settings = None
    if (source / "settings.json").is_file():
        settings = load_json(source / "settings.json", "source settings")
    return version, files, settings


def load_baselines(source):
    hashes, by_version = {}, {}
    for path in sorted((source / "evals" / "migrations").glob("baseline-*.json")):
        data = load_json(path, "baseline")
        by_version[data.get("kit_version")] = data
        for rel, digest in data.get("files", {}).items():
            hashes.setdefault(rel, set()).add(digest)
    return hashes, by_version


# ---------------------------------------------------------------- settings merge

def hook_key(hook):
    kind = hook.get("type")
    if kind == "prompt":
        return ("prompt", str(hook.get("prompt", ""))[:60])
    if kind == "command":
        return ("command", str(hook.get("command")), json.dumps(hook.get("args"), sort_keys=True))
    return (str(kind), json.dumps(hook, sort_keys=True))


def _label(event, matcher, key):
    return f"hooks.{event}[{matcher or '*'}] {' '.join(str(k) for k in key[1:])[:70]}"


def merge_hooks(live, new, base, rep):
    """Merge hook events -> matcher groups -> hooks. Returns the merged dict (live is not mutated)."""
    merged = copy.deepcopy(live)
    base = base if isinstance(base, dict) else {}
    for event in list(new) + [e for e in base if e not in new]:
        new_groups, base_groups = new.get(event, []), base.get(event, [])
        if event not in merged:
            if event not in new:
                continue  # kit dropped this event and the live settings already lack it
            merged[event] = copy.deepcopy(new_groups)
            rep["added"].append(f"hooks.{event}")
            continue
        groups = merged[event]
        removed_before = len(rep["removed"])
        matchers = []
        for group in list(new_groups) + list(base_groups):
            if group.get("matcher") not in matchers:
                matchers.append(group.get("matcher"))
        for matcher in matchers:
            n_hooks = next((g.get("hooks", []) for g in new_groups if g.get("matcher") == matcher), [])
            b_hooks = next((g.get("hooks", []) for g in base_groups if g.get("matcher") == matcher), [])
            live_group = next((g for g in groups if g.get("matcher") == matcher), None)
            if live_group is None:
                if n_hooks:
                    group = {"matcher": matcher, "hooks": copy.deepcopy(n_hooks)} if matcher is not None \
                        else {"hooks": copy.deepcopy(n_hooks)}
                    groups.append(group)
                    rep["added"].append(f"hooks.{event}[{matcher or '*'}]")
                continue
            live_hooks = live_group.setdefault("hooks", [])
            b_by_key = {hook_key(h): h for h in b_hooks}
            for hook in n_hooks:
                key = hook_key(hook)
                idx = next((i for i, h in enumerate(live_hooks) if hook_key(h) == key), None)
                if idx is None:
                    live_hooks.append(copy.deepcopy(hook))
                    rep["added"].append(_label(event, matcher, key))
                elif live_hooks[idx] != hook:
                    if key in b_by_key and live_hooks[idx] == b_by_key[key]:
                        live_hooks[idx] = copy.deepcopy(hook)
                        rep["updated"].append(_label(event, matcher, key))
                    else:
                        rep["collisions"].append(_label(event, matcher, key))
            new_keys = {hook_key(h) for h in n_hooks}
            for key, b_hook in b_by_key.items():
                if key not in new_keys:
                    idx = next((i for i, h in enumerate(live_hooks) if hook_key(h) == key and h == b_hook), None)
                    if idx is not None:
                        del live_hooks[idx]
                        rep["removed"].append(_label(event, matcher, key))
            if not live_hooks:
                groups.remove(live_group)
        if not groups and len(rep["removed"]) > removed_before:
            del merged[event]  # emptied by removing kit hooks; a list the user left empty is not touched
    return merged


def merge_value(path, live, new, base, rep):
    if live is MISSING:
        rep["added"].append(path)
        return copy.deepcopy(new)
    if live == new:
        return live
    if path == "hooks" and isinstance(live, dict) and isinstance(new, dict):
        return merge_hooks(live, new, None if base is MISSING else base, rep)
    if isinstance(live, dict) and isinstance(new, dict):
        merged = dict(live)
        for key, value in new.items():
            sub_base = base.get(key, MISSING) if isinstance(base, dict) else MISSING
            merged[key] = merge_value(f"{path}.{key}" if path else key, live.get(key, MISSING), value, sub_base, rep)
        return merged
    if isinstance(live, list) and isinstance(new, list) and all(isinstance(x, str) for x in live + new):
        merged = [x for x in live if not (isinstance(base, list) and x in base and x not in new)]
        for x in live:
            if x not in merged:
                rep["removed"].append(f"{path}: {x}")
        for x in new:
            if x not in merged:
                merged.append(x)
                rep["added"].append(f"{path}: {x}")
        return merged
    if base is not MISSING and live == base:
        rep["updated"].append(path)
        return copy.deepcopy(new)
    rep["collisions"].append(path)
    return live


def merge_settings(live, new, base):
    rep = {"added": [], "updated": [], "removed": [], "collisions": []}
    merged = merge_value("", live, new, base if base is not None else MISSING, rep)
    return merged, rep


# ---------------------------------------------------------------- plan

def _bounded(items):
    return {"count": len(items), "files": items[:LIST_LIMIT]}


def plan_root_mcp(project):
    """Merge the canonical roadmap registration into the project-root .mcp.json.

    Returns (action, bytes, patch) with action add | replace | keep | conflict. A user-customized roadmap entry is
    never overwritten: the live file stays, and the canonical form is reported as a conflict patch. The exact legacy
    1.13.0 roadmap entry is replaced like a missing one (planned as a normal replace, journaled like other root writes).
    """
    path = project / ROOT_MCP
    if is_link(path):
        raise UpgradeError(f"{path} is a link; refusing to read or write it; nothing was changed")
    if path.is_dir():
        raise UpgradeError(f"{path} is a directory; nothing was changed")
    if not path.is_file():
        doc = {"mcpServers": {"roadmap": ROADMAP_MCP_ENTRY}}
        return "add", (json.dumps(doc, indent=2) + "\n").encode("utf-8"), None
    doc = load_json(path, "project .mcp.json")
    servers = doc.get("mcpServers", {}) if isinstance(doc, dict) else None
    if not isinstance(servers, dict):
        raise UpgradeError(f"{path} must be a JSON object with an mcpServers object; nothing was changed")
    live = servers.get("roadmap")
    if live == ROADMAP_MCP_ENTRY:
        return "keep", None, None
    if live is None or live == LEGACY_ROADMAP_MCP_ENTRY:
        doc["mcpServers"] = {**servers, "roadmap": ROADMAP_MCP_ENTRY}
        return "replace", (json.dumps(doc, indent=2) + "\n").encode("utf-8"), None
    diff = difflib.unified_diff(
        (json.dumps(live, indent=2, sort_keys=True) + "\n").splitlines(keepends=True),
        (json.dumps(ROADMAP_MCP_ENTRY, indent=2, sort_keys=True) + "\n").splitlines(keepends=True),
        fromfile=f"live/{ROOT_MCP} mcpServers.roadmap", tofile=f"kit/{ROOT_MCP} mcpServers.roadmap")
    return "conflict", None, "".join(diff)


def build_plan(project, source):
    claude = project / ".claude"
    if source.resolve() == claude.resolve():
        raise UpgradeError("source and target are the same directory; run the tool from the kit package")
    version, kit_files, kit_settings = read_source(source)
    baseline_hashes, baselines = load_baselines(source)

    unsafe, unsafe_reasons = [], {}

    def guard(rel):
        """Register `rel` as unsafe (reported, never touched) and return False when it fails the path check."""
        reason = unsafe_reason(claude, rel)
        if reason:
            if rel not in unsafe:
                unsafe.append(rel)
            unsafe_reasons[rel] = reason
        return reason is None

    if unsafe_reason(claude, LEDGER):
        raise UpgradeError(f"{claude / LEDGER} is unsafe ({unsafe_reason(claude, LEDGER)}); nothing was changed")
    ledger = None
    if (claude / LEDGER).is_file():
        ledger = load_json(claude / LEDGER, "ledger")
        if not isinstance(ledger, dict) or not isinstance(ledger.get("files", {}), dict):
            raise UpgradeError(f"ledger {claude / LEDGER} has an unexpected structure; nothing was changed")
        installed = ledger.get("kit_version")
        parse_version(installed)
    else:
        installed = None
        if not unsafe_reason(claude, "VERSION") and (claude / "VERSION").is_file():
            text = (claude / "VERSION").read_text(encoding="utf-8", errors="replace").strip()
            try:
                parse_version(text)
                installed = text
            except UpgradeError:
                installed = None
    if installed is not None and parse_version(installed) > parse_version(version):
        raise UpgradeError(f"installed kit {installed} is newer than source {version}; refusing to downgrade")

    live_settings, settings_path = None, claude / "settings.json"
    settings_blocked = not guard("settings.json")
    if not settings_blocked and settings_path.is_file():
        live_settings = load_json(settings_path, "project settings")
        if not isinstance(live_settings, dict):
            raise UpgradeError(f"project settings {settings_path} is not a JSON object; nothing was changed")

    ledger_files = ledger.get("files", {}) if ledger else {}
    # What the installed kit last wrote: the ledger, else the bundled baseline of the installed version.
    installed_files = ledger_files if ledger else baselines.get(installed, {}).get("files", {})
    actions = {"add": [], "replace": [], "keep": [], "conflict": [], "retire": [], "unsafe": unsafe}
    retire_kept = {}  # modified retired files: kept live, still tracked at their baseline hash
    deletes = []
    contents, patches = {}, {}
    for rel, new_bytes in sorted(kit_files.items()):
        live_path = claude / rel
        if not guard(rel):
            continue
        if live_path.is_dir():
            raise UpgradeError(f"{live_path} is a directory but the kit ships a file there")
        if not live_path.is_file():
            actions["add"].append(rel)
            contents[rel] = new_bytes
            continue
        live = live_path.read_bytes()
        if sha(live) == sha(new_bytes):
            actions["keep"].append(rel)
            continue
        known = {ledger_files[rel]} if rel in ledger_files else baseline_hashes.get(rel, set())
        if sha(live) in known:
            actions["replace"].append(rel)
            contents[rel] = new_bytes
        else:
            actions["conflict"].append(rel)
            diff = difflib.unified_diff(
                live.replace(b"\r\n", b"\n").decode("utf-8", "replace").splitlines(keepends=True),
                new_bytes.replace(b"\r\n", b"\n").decode("utf-8", "replace").splitlines(keepends=True),
                fromfile=f"live/{rel}", tofile=f"kit-{version}/{rel}")
            patches[f"{CONFLICT_DIR}/{rel}.patch"] = "".join(diff).encode("utf-8")

    # Retire files the installed kit owned but the new package no longer ships (any kit directory).
    for rel, digest in sorted(installed_files.items()):
        parts = Path(rel).parts
        if (rel in kit_files or rel in (LEDGER, "settings.json") or not isinstance(digest, str) or not parts
                or Path(rel).is_absolute() or ".." in parts or SKIP_DIRS.intersection(parts)
                or rel.endswith((".pyc", ".pyo"))):
            continue
        live_path = claude / rel
        if not guard(rel):
            retire_kept[rel] = digest  # tampered or link-escaping ledger key: keep tracking, never touch
            continue
        if not live_path.is_file():
            continue
        live = live_path.read_bytes()
        if sha(live) == digest:
            actions["retire"].append(rel)
            deletes.append(rel)
        else:
            actions["conflict"].append(rel)
            retire_kept[rel] = digest
            diff = difflib.unified_diff(
                live.replace(b"\r\n", b"\n").decode("utf-8", "replace").splitlines(keepends=True), [],
                fromfile=f"live/{rel}", tofile=f"kit-{version}/(no longer shipped)")
            patches[f"{CONFLICT_DIR}/{rel}.patch"] = "".join(diff).encode("utf-8")

    settings = {"action": "none", "added": [], "updated": [], "removed": [], "collisions": []}
    settings_bytes = None
    if kit_settings is not None and not settings_blocked:
        if live_settings is None:
            settings["action"] = "add"
            settings_bytes = (source / "settings.json").read_bytes()
        else:
            base = ledger.get("settings_kit") if ledger else None
            if base is None and installed in baselines:
                base = baselines[installed].get("settings")
            merged, rep = merge_settings(live_settings, kit_settings, base)
            settings.update(rep)
            if merged != live_settings:
                settings["action"] = "merge"
                settings_bytes = (json.dumps(merged, indent=2) + "\n").encode("utf-8")

    root_action, root_bytes, root_patch = plan_root_mcp(project)
    if root_action == "conflict":
        actions["conflict"].append(ROOT_MCP)
        patches[f"{CONFLICT_DIR}/{ROOT_MCP}.patch"] = root_patch.encode("utf-8")
    elif root_action != "keep":
        actions[root_action].append(ROOT_MCP)

    new_files = {}
    for rel in kit_files:
        if rel in actions["conflict"] or rel in unsafe:
            if rel in ledger_files:
                new_files[rel] = ledger_files[rel]
        else:
            new_files[rel] = sha(kit_files[rel])
    new_files.update(retire_kept)
    new_ledger = {"kit_version": version, "files": dict(sorted(new_files.items())),
                  "settings_kit": kit_settings}
    ledger_bytes = (json.dumps(new_ledger, indent=1, sort_keys=True) + "\n").encode("utf-8")

    writes = [(rel, contents[rel]) for rel in sorted(contents)]
    if settings_bytes is not None:
        writes.append(("settings.json", settings_bytes))
    if root_bytes is not None:
        writes.append((ROOT_PREFIX + ROOT_MCP, root_bytes))
    for rel, data in sorted(patches.items()):
        if not guard(rel):
            continue
        if not (claude / rel).is_file() or (claude / rel).read_bytes() != data:
            writes.append((rel, data))
    if not (claude / LEDGER).is_file() or (claude / LEDGER).read_bytes() != ledger_bytes:
        writes.append((LEDGER, ledger_bytes))

    return {"source_version": version, "installed_version": installed, "actions": actions, "settings": settings,
            "writes": writes, "deletes": deletes, "patch_paths": sorted(patches), "unsafe_reasons": unsafe_reasons}


def plan_report(plan):
    return {
        "source_version": plan["source_version"], "installed_version": plan["installed_version"],
        **{name: _bounded(items) for name, items in plan["actions"].items()},
        "settings": {"action": plan["settings"]["action"],
                     **{k: _bounded(plan["settings"][k]) for k in ("added", "updated", "removed", "collisions")}},
        "pending_writes": len(plan["writes"]) + len(plan["deletes"]),
    }


# ---------------------------------------------------------------- transaction

def _retry(operation, attempts=6):
    """Run a filesystem operation, briefly retrying Windows sharing violations (antivirus, indexers)."""
    for attempt in range(attempts):
        try:
            return operation()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def _make_writable(path):
    """Clear the read-only attribute: on Windows it blocks os.replace and unlink of the destination."""
    if os.path.exists(path):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def force_unlink(path):
    _make_writable(path)
    _retry(lambda: os.unlink(path))


def atomic_write(path, data):
    """Replace `path` atomically; a read-only destination is replaced and keeps its read-only mode."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".kit-tmp-")
    mode = stat.S_IMODE(os.stat(path).st_mode) if os.path.exists(path) else None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
            _make_writable(path)
        try:
            _retry(lambda: os.replace(tmp, path))
        except OSError:
            if mode is not None and os.path.exists(path):
                os.chmod(path, mode)
            raise
    finally:
        if os.path.exists(tmp):
            force_unlink(tmp)


def snapshot(root):
    """Exact tree state (raw file hashes plus directories) used to verify rollback."""
    files, dirs = {}, set()
    for rel, kind, path in iter_tree(root):
        if kind == "dir":
            dirs.add(rel)
        elif kind == "link":  # recorded, never followed or read
            files[rel] = "link:" + (os.readlink(path) if path.is_symlink() else "reparse-point")
        else:
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files, dirs


class Transaction:
    def __init__(self, claude, backup_dir, project):
        self.claude, self.backup_dir, self.project = claude, backup_dir, project
        self.journal, self.created_dirs = [], []

    def _flush_journal(self):
        atomic_write(self.backup_dir / "journal.json", json.dumps(self.journal, indent=1).encode("utf-8"))

    def _ensure_dir(self, directory):
        missing = []
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        for path in reversed(missing):
            path.mkdir()
            self.created_dirs.append(path)

    def _check(self, rel):
        reason = unsafe_reason(self.claude, rel)
        if reason:
            raise UpgradeError(f"refusing unsafe path: {reason}")

    def _locate(self, rel):
        """(base, plain_rel, backup_rel) for a `.claude` key or a project-root file key (ROOT_PREFIX)."""
        if rel.startswith(ROOT_PREFIX):
            name = rel[len(ROOT_PREFIX):]
            if name not in ROOT_FILES:
                raise UpgradeError(f"refusing unknown project-root file {name!r}")
            if is_link(self.project / name):
                raise UpgradeError(f"{self.project / name} is a link; refusing to write it")
            return self.project, name, Path("project") / name
        self._check(rel)
        return self.claude, rel, Path(".claude") / rel

    def write(self, rel, data):
        base, plain, _ = self._locate(rel)
        path = base / plain
        self.journal.append({"op": "replace" if path.is_file() else "create", "path": rel})
        self._flush_journal()
        self._ensure_dir(path.parent)
        atomic_write(path, data)
        if FAULT_HOOK is not None:
            FAULT_HOOK(len(self.journal))

    def delete(self, rel):
        self._check(rel)
        path = self.claude / rel
        self.journal.append({"op": "delete", "path": rel})
        self._flush_journal()
        force_unlink(path)
        self._prune_empty_parents(path.parent)
        if FAULT_HOOK is not None:
            FAULT_HOOK(len(self.journal))

    def _prune_empty_parents(self, directory):
        """Remove directories the delete just emptied, never a top-level kit folder (agents/, skills/, ...) and
        never a directory that still holds anything. Rollback recreates them via the delete journal entry."""
        while directory != self.claude and directory.parent != self.claude:
            try:
                directory.rmdir()
            except OSError:  # not empty (user files kept) or otherwise in use: leave it
                return
            directory = directory.parent

    def rollback(self):
        """Undo journaled ops newest-first. Each op is idempotent: a journal entry is written before its effect, so
        an op whose effect never happened (e.g. unlink blocked by an open handle) finds the pre-op content in place
        and is a no-op."""
        for entry in reversed(self.journal):
            base, plain, backup_rel = self._locate(entry["path"])
            path = base / plain
            backup = self.backup_dir / backup_rel
            if entry["op"] in ("replace", "delete"):
                original = backup.read_bytes()
                if path.is_file() and path.read_bytes() == original:
                    if entry["op"] == "delete":
                        shutil.copymode(backup, path)  # force_unlink may already have cleared read-only
                    continue
                self._ensure_dir(path.parent)
                atomic_write(path, original)
                shutil.copymode(backup, path)
            elif path.exists():
                force_unlink(path)
        for directory in reversed(self.created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass


def make_backup(project, claude):
    base = Path(tempfile.gettempdir()) / "kit-upgrade-backups"
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup, counter = base / f"{project.name}-{stamp}", 0
    while backup.exists():
        counter += 1
        backup = base / f"{project.name}-{stamp}-{counter}"
    backup.mkdir(parents=True)
    if claude.exists():
        (backup / ".claude").mkdir()
        for rel, kind, path in iter_tree(claude):  # links are left out: the tool never modifies or follows them
            if kind == "dir":
                (backup / ".claude" / rel).mkdir()
            elif kind == "file":
                shutil.copy2(path, backup / ".claude" / rel)
    root_file = project / ROOT_MCP
    if root_file.is_file() and not is_link(root_file):  # the root file is journaled like the .claude files
        (backup / "project").mkdir()
        shutil.copy2(root_file, backup / "project" / ROOT_MCP)
    return backup


def apply_plan(project, plan):
    claude = project / ".claude"
    before = snapshot(claude) if claude.exists() else ({}, set())
    backup = make_backup(project, claude)
    print(f"backup: {backup}")
    txn = Transaction(claude, backup, project)
    try:
        for rel in plan["deletes"]:
            txn.delete(rel)
        for rel, data in plan["writes"]:
            txn.write(rel, data)
    except BaseException as exc:
        try:
            txn.rollback()
            if claude.exists() and snapshot(claude) != before or (not claude.exists() and before != ({}, set())):
                raise UpgradeError("rollback verification failed")
        except Exception as rb_exc:
            raise UpgradeError(f"apply failed ({exc!r}) and rollback is incomplete ({rb_exc}); "
                               f"restore .claude from backup {backup}") from exc
        if isinstance(exc, Exception):
            raise UpgradeError(f"apply failed ({exc!r}); .claude was restored to its exact pre-upgrade state "
                               f"(verified); backup kept at {backup}") from exc
        raise


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(description="Safely install or upgrade the .claude kit in the current project.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="print a JSON plan; change nothing")
    mode.add_argument("--apply", action="store_true", help="apply the upgrade with backup and rollback")
    parser.add_argument("--source", help="kit package directory (default: the package containing this tool)")
    args = parser.parse_args(argv)
    source = Path(args.source) if args.source else Path(__file__).resolve().parent.parent
    project = Path.cwd()
    try:
        plan = build_plan(project, source)
        if args.check:
            print(json.dumps(plan_report(plan), indent=1))
            return 0
        conflicts = plan["actions"]["conflict"]
        changed = bool(plan["writes"] or plan["deletes"])
        if changed:
            apply_plan(project, plan)
        counts = ", ".join(f"{k}={len(v)}" for k, v in plan["actions"].items())
        print(f"kit {plan['installed_version'] or 'none'} -> {plan['source_version']}: {counts}")
        for kind in ("added", "updated", "removed", "collisions"):
            for item in plan["settings"][kind][:LIST_LIMIT]:
                print(f"settings {kind}: {item}")
        for rel in plan["deletes"][:LIST_LIMIT]:
            print(f"retired (no longer shipped, unmodified; copy in backup): {rel}")
        for rel in conflicts[:LIST_LIMIT]:
            print(f"conflict (kept live file): {rel} -> .claude/{CONFLICT_DIR}/{rel}.patch")
        unsafe = plan["actions"]["unsafe"]
        for rel in unsafe[:LIST_LIMIT]:
            print(f"unsafe (skipped, not read or changed): {plan['unsafe_reasons'][rel]}")
        print(NEW_SESSION_LINE if changed else "No changes; nothing to reload.")
        return 2 if conflicts or unsafe else 0
    except UpgradeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
