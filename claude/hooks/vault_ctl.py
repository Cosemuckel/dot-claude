#!/usr/bin/env python3
"""Deterministic project-vault controller for the Claude Orchestration Kit.

The project vault is an Obsidian-compatible markdown folder (`<project>/project-vault/`) that
is a `git worktree` of the dedicated `obsidian` branch. The vault-keeper agent only writes
markdown; every git, bootstrap, and change-detection step lives here so it is deterministic,
stdlib-only, and testable.

Isolation guarantees:
- Every git call against the vault is `git -C <vault> ...` with an argv list (no shell). The
  user's branch, index, and HEAD are never touched.
- The vault is never reset, cleaned, or rewritten. Uncommitted vault changes are user edits and
  are snapshot-committed (`commit --actor user`) before anything else.
- Hook entry points (`session-start`, `prompt-check`) always exit 0 and report failures inside
  the context line they emit.

Subcommands: ensure, status, diff, commit, log, open, next-id, tracker, session-start, prompt-check.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

VAULT_DIRNAME = "project-vault"
BRANCH = "obsidian"
LOCK_NAME = ".vault.lock"
SYNC_MARKER = ".vault-synced"
DIFF_CAP_BYTES = 20_000
OPEN_LINE_CAP = 10
GIT_TIMEOUT = 30
BOOT_MESSAGE = "claude(boot): initialize vault"
IDENTITY_ARGS = ["-c", "user.name=claude-vault", "-c", "user.email=claude-vault@localhost"]
USER_AUTHOR = "vault-user <vault-user@local>"
DONE_STATUSES = {"done", "dropped"}
RESUME_STATUSES = {"in-progress", "paused"}
TRACKER_START = "<!-- tracker:start -->"
TRACKER_END = "<!-- tracker:end -->"
# Environment variables that would redirect git away from the `-C <vault>` target.
GIT_ENV_STRIP = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"}

SEED_FILES = {
    ".gitignore": (
        ".obsidian/workspace*.json\n"
        ".obsidian/cache\n"
        ".trash/\n"
        f"{SYNC_MARKER}\n"
        f"{LOCK_NAME}\n"
    ),
    "Overview.md": (
        "# Project Overview\n\n"
        "Describe the project here. This prose is yours to edit.\n\n"
        "## Progress\n\n"
        f"{TRACKER_START}\n{TRACKER_END}\n"
    ),
    "Inbox.md": (
        "# Inbox\n\n"
        "Add free-text bullets under `user-new`. Claude files each one into an issue or task and moves it to\n"
        "`processed`. A bullet that starts with `? ` is waiting for your clarification.\n\n"
        "## user-new\n\n"
        "## processed\n"
    ),
}


class GitMissing(RuntimeError):
    """Raised when the git executable is not on PATH."""


class VaultError(RuntimeError):
    """A vault operation failed in a way the caller should surface."""


# --------------------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------------------

def _git_exe() -> str:
    exe = shutil.which("git")
    if not exe:
        raise GitMissing("git is not available on PATH")
    return exe


def _run_git(argv: list[str], timeout: int = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            [_git_exe(), *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise VaultError(f"git {argv[0] if argv else ''} timed out after {timeout}s") from exc


def _pgit(project: Path, args: list[str]) -> subprocess.CompletedProcess:
    """git against the user's project repository (read-mostly: rev-parse, worktree add/prune).

    autocrlf is disabled so a worktree checkout writes the vault with LF, matching the vault's own git calls.
    """
    return _run_git(["-C", str(project), "-c", "core.autocrlf=false", *args])


def _vgit(vault: Path, args: list[str], identity: bool = False) -> subprocess.CompletedProcess:
    """git against the vault. CRLF conversion is disabled so Windows autocrlf cannot fake dirty files."""
    base = ["-C", str(vault), "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.quotepath=false"]
    if identity:
        base += IDENTITY_ARGS
    return _run_git([*base, *args])


def _has_identity(vault: Path) -> bool:
    name = _vgit(vault, ["config", "user.name"])
    email = _vgit(vault, ["config", "user.email"])
    return bool(name.returncode == 0 and name.stdout.strip() and email.returncode == 0 and email.stdout.strip())


def _git_error(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or proc.stdout or "").strip().splitlines()
    return text[-1] if text else f"git exited {proc.returncode}"


# --------------------------------------------------------------------------------------
# project / vault discovery
# --------------------------------------------------------------------------------------

def resolve_project(arg: str | None, payload_cwd: str | None = None) -> Path:
    for candidate in (arg, os.environ.get("CLAUDE_PROJECT_DIR"), payload_cwd):
        if candidate:
            return Path(candidate).resolve()
    return Path.cwd().resolve()


def vault_path(project: Path) -> Path:
    return Path(project) / VAULT_DIRNAME


def vault_mode(project: Path) -> str:
    """'git' when the vault has a .git, 'plain' for a bare directory, 'missing' otherwise."""
    vault = vault_path(project)
    if (vault / ".git").exists():
        return "git"
    if vault.is_dir():
        return "plain"
    return "missing"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_seed_files(vault: Path) -> None:
    vault.mkdir(parents=True, exist_ok=True)
    for name, text in SEED_FILES.items():
        target = vault / name
        if not target.exists():
            _write_text(target, text)


def _ensure_exclude(project: Path) -> None:
    """Add `/project-vault/` to the repository-local exclude file; no tracked file is edited."""
    top = _pgit(project, ["rev-parse", "--show-toplevel"])
    path_out = _pgit(project, ["rev-parse", "--git-path", "info/exclude"])
    if top.returncode != 0 or path_out.returncode != 0:
        return
    toplevel = Path(top.stdout.strip()).resolve()
    try:
        rel = project.resolve().relative_to(toplevel).as_posix()
    except ValueError:
        return
    pattern = "/" + ("" if rel == "." else rel + "/") + VAULT_DIRNAME + "/"
    exclude = Path(path_out.stdout.strip())
    if not exclude.is_absolute():
        exclude = project / exclude
    existing = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.exists() else []
    if pattern in (line.strip() for line in existing):
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if not existing or exclude.read_text(encoding="utf-8", errors="replace").endswith("\n") else "\n"
    with open(exclude, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{prefix}{pattern}\n")


def _commit_all(vault: Path, message: str, author: str | None = None) -> tuple[bool, str]:
    """Stage everything in the vault and commit. Returns (committed, short-hash-or-reason)."""
    add = _vgit(vault, ["add", "-A"])
    if add.returncode != 0:
        raise VaultError(f"git add failed: {_git_error(add)}")
    if _vgit(vault, ["diff", "--cached", "--quiet"]).returncode == 0:
        return False, "nothing-to-commit"
    args = ["commit", "--no-verify", "-q", "-m", message]
    if author:
        args.append(f"--author={author}")
    commit = _vgit(vault, args, identity=not _has_identity(vault))
    if commit.returncode != 0:
        raise VaultError(f"git commit failed: {_git_error(commit)}")
    head = _vgit(vault, ["rev-parse", "--short", "HEAD"])
    return True, head.stdout.strip()


def _vault_branch(vault: Path) -> str:
    out = _vgit(vault, ["symbolic-ref", "--short", "-q", "HEAD"])
    return out.stdout.strip() if out.returncode == 0 else ""


def _touch_marker(vault: Path) -> None:
    marker = vault / SYNC_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(time.time()), encoding="ascii")
    now = time.time()
    os.utime(marker, (now, now))


# --------------------------------------------------------------------------------------
# ensure
# --------------------------------------------------------------------------------------

def ensure(project: Path) -> dict[str, Any]:
    """Idempotently make the vault exist. Returns {"state": ..., "vault": ..., optional "detail"}.

    States: existing, reattached, created, standalone, no-git, disabled, unavailable.
    """
    project = Path(project).resolve()
    vault = vault_path(project)
    result: dict[str, Any] = {"vault": str(vault)}
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        return {**result, "state": "disabled"}
    try:
        has_git = shutil.which("git") is not None
        if (vault / ".git").exists():
            if has_git:
                _ensure_exclude(project)
            return {**result, "state": "existing"}

        non_empty = vault.is_dir() and any(vault.iterdir())
        if vault.is_dir() and not non_empty:
            vault.rmdir()

        if not has_git:
            _write_seed_files(vault)
            if not (vault / SYNC_MARKER).exists():
                _touch_marker(vault)
            return {**result, "state": "no-git", "detail": "git not found; change detection uses file mtimes"}

        if non_empty:
            return {**result, **_init_standalone(vault)}

        in_repo = _pgit(project, ["rev-parse", "--is-inside-work-tree"]).stdout.strip() == "true"
        if in_repo:
            has_commit = _pgit(project, ["rev-parse", "--verify", "-q", "HEAD"]).returncode == 0
            has_branch = _pgit(project, ["rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"]).returncode == 0
            if has_branch:
                _ensure_exclude(project)
                _pgit(project, ["worktree", "prune"])
                add = _pgit(project, ["worktree", "add", str(vault), BRANCH])
                if add.returncode != 0:
                    return {**result, "state": "unavailable", "detail": f"worktree add failed: {_git_error(add)}"}
                return {**result, "state": "reattached"}
            if has_commit:
                _ensure_exclude(project)
                return {**result, **_create_orphan_worktree(project, vault)}
        return {**result, **_init_standalone(vault)}
    except GitMissing:
        return {**result, "state": "unavailable", "detail": "git disappeared during setup"}
    except (VaultError, OSError) as exc:
        return {**result, "state": "unavailable", "detail": str(exc)}


def _create_orphan_worktree(project: Path, vault: Path) -> dict[str, Any]:
    orphan = _pgit(project, ["worktree", "add", "--orphan", "-b", BRANCH, str(vault)])
    if orphan.returncode != 0:
        # git < 2.42 has no --orphan: detach at HEAD, switch to an orphan branch, drop inherited files.
        if vault.exists() and not (vault / ".git").exists():
            shutil.rmtree(vault, ignore_errors=True)
        _pgit(project, ["worktree", "prune"])
        detach = _pgit(project, ["worktree", "add", "--detach", str(vault), "HEAD"])
        if detach.returncode != 0:
            return {"state": "unavailable", "detail": f"worktree add failed: {_git_error(detach)}"}
        switch = _vgit(vault, ["checkout", "--orphan", BRANCH])
        if switch.returncode != 0:
            return {"state": "unavailable", "detail": f"orphan checkout failed: {_git_error(switch)}"}
        _vgit(vault, ["rm", "-rf", "--quiet", "."])
    _write_seed_files(vault)
    _commit_all(vault, BOOT_MESSAGE)
    return {"state": "created"}


def _init_standalone(vault: Path) -> dict[str, Any]:
    vault.mkdir(parents=True, exist_ok=True)
    init = _run_git(["init", "-q", "-b", BRANCH, str(vault)])
    if init.returncode != 0:
        init = _run_git(["init", "-q", str(vault)])
        if init.returncode != 0:
            return {"state": "unavailable", "detail": f"git init failed: {_git_error(init)}"}
        _vgit(vault, ["symbolic-ref", "HEAD", f"refs/heads/{BRANCH}"])
    _write_seed_files(vault)
    _commit_all(vault, BOOT_MESSAGE)
    return {"state": "standalone"}


# --------------------------------------------------------------------------------------
# status / diff / commit / log
# --------------------------------------------------------------------------------------

def _ignored_for_detection(rel: str) -> bool:
    """Paths whose changes never need keeper attention (Obsidian UI state, trash, bookkeeping)."""
    first = rel.replace("\\", "/").split("/", 1)[0]
    return first in {".obsidian", ".trash", ".git"} or rel in {SYNC_MARKER, LOCK_NAME}


def _plain_dirty(vault: Path) -> list[str]:
    marker = vault / SYNC_MARKER
    threshold = marker.stat().st_mtime if marker.exists() else 0.0
    dirty: list[str] = []
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in {".obsidian", ".trash", ".git"}]
        for name in files:
            full = Path(root) / name
            rel = full.relative_to(vault).as_posix()
            if _ignored_for_detection(rel):
                continue
            if full.stat().st_mtime > threshold:
                dirty.append(rel)
    return sorted(dirty)


def _git_dirty(vault: Path) -> list[str]:
    proc = _vgit(vault, ["status", "--porcelain=v1", "-z", "-uall"])
    if proc.returncode != 0:
        raise VaultError(f"git status failed: {_git_error(proc)}")
    entries = proc.stdout.split("\0")
    dirty: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            index += 1  # rename/copy entries carry the original path as the next field
        if not _ignored_for_detection(path):
            dirty.append(path)
    return sorted(set(dirty))


def _project_branch(project: Path) -> str:
    try:
        out = _pgit(project, ["symbolic-ref", "--short", "-q", "HEAD"])
    except (GitMissing, VaultError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def status(project: Path) -> dict[str, Any]:
    """Dirty files = uncommitted changes. Claude commits right after each write, so these are user edits."""
    project = Path(project).resolve()
    vault = vault_path(project)
    mode = vault_mode(project)
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        return {"mode": "disabled", "dirty": [], "count": 0}
    if mode == "missing":
        raise VaultError("vault does not exist; run `ensure` first")
    # `now` and `project_branch` exist because the keeper has no clock and no git access of its own.
    now = time.strftime("%Y-%m-%dT%H:%M")
    if mode == "plain":
        dirty = _plain_dirty(vault)
        return {"mode": "no-git", "dirty": dirty, "count": len(dirty), "now": now, "project_branch": ""}
    dirty = _git_dirty(vault)
    return {"mode": "git", "branch": _vault_branch(vault), "dirty": dirty, "count": len(dirty),
            "now": now, "project_branch": _project_branch(project)}


def diff(project: Path) -> str:
    """`git diff HEAD` (minus Obsidian UI state) plus untracked file names, capped at ~20KB."""
    project = Path(project).resolve()
    vault = vault_path(project)
    if vault_mode(project) != "git":
        info = status(project)
        return "no git history in this vault; changed files (by mtime):\n" + "\n".join(info["dirty"])
    has_head = _vgit(vault, ["rev-parse", "--verify", "-q", "HEAD"]).returncode == 0
    text = ""
    if has_head:
        proc = _vgit(vault, ["diff", "HEAD", "--no-color", "--no-ext-diff", "--no-textconv", "--", ".", ":(exclude).obsidian"])
        if proc.returncode != 0:
            raise VaultError(f"git diff failed: {_git_error(proc)}")
        text = proc.stdout
    untracked = _vgit(vault, ["ls-files", "--others", "--exclude-standard"])
    names = [n for n in untracked.stdout.splitlines() if not _ignored_for_detection(n)]
    if names:
        text += "\n# untracked files:\n" + "\n".join(names) + "\n"
    if len(text.encode("utf-8")) > DIFF_CAP_BYTES:
        text = text.encode("utf-8")[:DIFF_CAP_BYTES].decode("utf-8", errors="ignore") + "\n# ... diff truncated at 20KB\n"
    return text


class _VaultLock:
    """Exclusive-create lock so two commits cannot interleave in the vault."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path = path
        self.timeout = timeout
        self.acquired = False

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="ascii") as handle:
                    handle.write(f"{os.getpid()} {time.time()}\n")
                self.acquired = True
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 60:
                        self.path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise VaultError("vault lock timed out; another commit may be running")
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        if self.acquired:
            self.path.unlink(missing_ok=True)


def commit(project: Path, actor: str, message: str | None) -> tuple[int, str]:
    """Commit the whole vault. Returns (exit_code, output). Exit 2 means the vault is not on `obsidian`."""
    project = Path(project).resolve()
    vault = vault_path(project)
    if actor not in {"user", "claude"}:
        raise VaultError("--actor must be user or claude")
    mode = vault_mode(project)
    if mode == "missing":
        raise VaultError("vault does not exist; run `ensure` first")
    if mode == "plain":
        _touch_marker(vault)
        return 0, "no-git-synced"
    branch = _vault_branch(vault)
    if branch != BRANCH:
        return 2, f"refusing to commit: vault HEAD is {branch or 'detached'!r}, expected {BRANCH!r}"
    with _VaultLock(vault / LOCK_NAME):
        if not message or not message.strip():
            if actor == "claude":
                raise VaultError("commit -m is required for --actor claude")
            names = _git_dirty(vault)
            message = "user: edits in " + ", ".join(names[:5]) + (f" (+{len(names) - 5} more)" if len(names) > 5 else "")
        message = message.strip()[:300]
        committed, detail = _commit_all(vault, message, author=USER_AUTHOR if actor == "user" else None)
    return 0, detail if committed else "nothing-to-commit"


def log(project: Path, count: int) -> str:
    vault = vault_path(Path(project).resolve())
    if vault_mode(Path(project).resolve()) != "git":
        return "no git history in this vault"
    count = max(1, min(int(count), 200))
    proc = _vgit(vault, ["log", f"-n{count}", "--date=short", "--pretty=format:%h %ad %an %s"])
    if proc.returncode != 0:
        raise VaultError(f"git log failed: {_git_error(proc)}")
    return proc.stdout


# --------------------------------------------------------------------------------------
# notes: frontmatter, open items, ids, tracker
# --------------------------------------------------------------------------------------

def parse_frontmatter(text: str) -> dict[str, str]:
    """Single-line `key: value` frontmatter only (no YAML dependency)."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return data
        match = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if match:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            data[match.group(1)] = value
    return {}  # unterminated frontmatter is treated as no frontmatter


def _wikilinks(value: str) -> list[str]:
    return [m.strip() for m in re.findall(r"\[\[([^\]|#]+)", value)]


def load_notes(project: Path) -> list[dict[str, Any]]:
    vault = vault_path(Path(project))
    notes: list[dict[str, Any]] = []
    for folder in ("issues", "tasks"):
        directory = vault / folder
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            try:
                meta = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            note_id = meta.get("id") or "-".join(path.stem.split("-")[:2])
            notes.append({
                "stem": path.stem,
                "id": note_id,
                "type": meta.get("type") or ("issue" if folder == "issues" else "task"),
                "title": meta.get("title") or path.stem,
                "status": meta.get("status") or "new",
                "parents": _wikilinks(meta.get("parents", "")),
            })
    return notes


def _inbox_unprocessed(vault: Path) -> int:
    inbox = vault / "Inbox.md"
    if not inbox.exists():
        return 0
    count = 0
    inside = False
    for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "user-new"
            continue
        if inside:
            match = re.match(r"^\s*[-*]\s+(\S.*)$", line)
            if match and not match.group(1).startswith("?"):
                count += 1
    return count


def open_items(project: Path) -> dict[str, Any]:
    project = Path(project).resolve()
    notes = load_notes(project)
    open_notes = [n for n in notes if n["status"] not in DONE_STATUSES]
    return {
        "open": [
            {k: n[k] for k in ("id", "type", "title", "status", "parents")}
            for n in open_notes
        ],
        "inbox_unprocessed": _inbox_unprocessed(vault_path(project)),
        "resume": [n["id"] for n in open_notes if n["status"] in RESUME_STATUSES],
    }


def next_id(project: Path, kind: str) -> str:
    prefix = {"issue": "I", "task": "T"}.get(kind)
    if prefix is None:
        raise VaultError("next-id kind must be issue or task")
    folder = vault_path(Path(project).resolve()) / ("issues" if kind == "issue" else "tasks")
    highest = 0
    if folder.is_dir():
        for path in folder.glob(f"{prefix}-*.md"):
            match = re.match(rf"^{prefix}-(\d+)", path.stem)
            if match:
                highest = max(highest, int(match.group(1)))
    return f"{prefix}-{highest + 1:04d}"


def render_tracker(notes: list[dict[str, Any]]) -> str:
    """Nested bullet tree, roots first; a multi-parent note appears under each parent."""
    by_stem = {n["stem"]: n for n in notes}
    by_id = {n["id"]: n for n in notes}

    def resolve(token: str) -> str | None:
        if token in by_stem:
            return token
        note = by_id.get(token) or by_id.get("-".join(token.split("-")[:2]))
        return note["stem"] if note else None

    children: dict[str, list[str]] = {n["stem"]: [] for n in notes}
    roots: list[str] = []
    for note in sorted(notes, key=lambda n: n["stem"]):
        parents = [p for p in (resolve(t) for t in note["parents"]) if p and p != note["stem"]]
        if not parents:
            roots.append(note["stem"])
        for parent in dict.fromkeys(parents):
            children[parent].append(note["stem"])

    lines: list[str] = []

    def emit(stem: str, depth: int, path: tuple[str, ...]) -> None:
        note = by_stem[stem]
        box = "x" if note["status"] == "done" else "-" if note["status"] == "dropped" else " "
        lines.append(f"{'  ' * depth}- [{box}] [[{stem}]] ({note['status']})")
        for child in children[stem]:
            if child not in path:  # guard against parent cycles
                emit(child, depth + 1, path + (stem,))

    for stem in roots:
        emit(stem, 0, ())
    # Notes only reachable through a parent cycle would otherwise vanish from the tree.
    shown = "\n".join(lines)
    for note in sorted(notes, key=lambda n: n["stem"]):
        if f"[[{note['stem']}]]" not in shown:
            emit(note["stem"], 0, ())
            shown = "\n".join(lines)
    return "\n".join(lines)


def write_tracker(project: Path) -> dict[str, Any]:
    project = Path(project).resolve()
    overview = vault_path(project) / "Overview.md"
    tree = render_tracker(load_notes(project))
    block = f"{TRACKER_START}\n{tree}\n{TRACKER_END}" if tree else f"{TRACKER_START}\n{TRACKER_END}"
    text = overview.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") if overview.exists() else "# Project Overview\n"
    start, end = text.find(TRACKER_START), text.find(TRACKER_END)
    if start >= 0 and end > start:
        text = text[:start] + block + text[end + len(TRACKER_END):]
    else:
        text = text.rstrip("\n") + f"\n\n## Progress\n\n{block}\n"
    if not text.endswith("\n"):
        text += "\n"
    _write_text(overview, text)
    return {"notes": len(load_notes(project)), "overview": str(overview)}


# --------------------------------------------------------------------------------------
# hook entry points (always exit 0)
# --------------------------------------------------------------------------------------

def _context_json(event: str, context: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})


def build_session_start(project: Path) -> str:
    info = ensure(project)
    state = info["state"]
    if state == "disabled":
        return "VAULT: disabled"
    if state == "unavailable":
        return f"VAULT: unavailable ({info.get('detail', 'unknown error')})"
    try:
        current = status(project)
        summary = open_items(project)
    except (VaultError, GitMissing, OSError) as exc:
        return f"VAULT: unavailable ({exc})"
    items = summary["open"]
    header = (f"VAULT: {state} | dirty={current['count']} | open={len(items)} | "
              f"inbox={summary['inbox_unprocessed']} | resume={','.join(summary['resume']) or 'none'}")
    lines = [header]
    if current["count"]:
        lines.append("DIRTY: " + ", ".join(current["dirty"][:8]) + (" ..." if current["count"] > 8 else ""))
    for item in items[:OPEN_LINE_CAP]:
        parents = ",".join(item["parents"]) or "-"
        lines.append(f"OPEN: {item['id']} {item['status']} {item['title']} (parents: {parents})")
    if len(items) > OPEN_LINE_CAP:
        lines.append(f"OPEN: ... +{len(items) - OPEN_LINE_CAP} more")
    return "\n".join(lines)


def build_prompt_check(project: Path) -> str:
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        return "VAULT: disabled"
    try:
        if vault_mode(project) == "missing":
            return "VAULT: unavailable (vault not initialized; restart the session)"
        current = status(project)
    except (VaultError, GitMissing, OSError) as exc:
        return f"VAULT: unavailable ({exc})"
    if current["count"] == 0:
        return "VAULT: clean"
    names = ", ".join(current["dirty"][:6]) + (" ..." if current["count"] > 6 else "")
    return f"VAULT: dirty ({current['count']} files: {names})"


def _read_hook_payload() -> dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        value = json.loads(sys.stdin.read() or "{}")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _run_hook(kind: str, project_arg: str | None) -> int:
    event = "SessionStart" if kind == "session-start" else "UserPromptSubmit"
    try:
        payload = _read_hook_payload()
        project = resolve_project(project_arg, payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
        context = build_session_start(project) if kind == "session-start" else build_prompt_check(project)
    except Exception as exc:  # hooks must never fail the session
        context = f"VAULT: unavailable ({type(exc).__name__}: {exc})"
    print(_context_json(event, context))
    return 0


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vault_ctl.py", description="Project vault controller.")
    parser.add_argument("--project", help="project directory (default: CLAUDE_PROJECT_DIR, then cwd)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ensure")
    sub.add_parser("status")
    sub.add_parser("diff")
    commit_p = sub.add_parser("commit")
    commit_p.add_argument("--actor", required=True, choices=["user", "claude"])
    commit_p.add_argument("-m", "--message")
    log_p = sub.add_parser("log")
    log_p.add_argument("-n", type=int, default=10)
    sub.add_parser("open")
    id_p = sub.add_parser("next-id")
    id_p.add_argument("kind", choices=["issue", "task"])
    sub.add_parser("tracker")
    sub.add_parser("session-start")
    sub.add_parser("prompt-check")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = _build_parser().parse_args(argv)
    if args.command in {"session-start", "prompt-check"}:
        return _run_hook(args.command, args.project)
    project = resolve_project(args.project)
    try:
        if args.command == "ensure":
            result = ensure(project)
            print(json.dumps(result))
            return 1 if result["state"] == "unavailable" else 0
        if args.command == "status":
            print(json.dumps(status(project)))
        elif args.command == "diff":
            sys.stdout.write(diff(project))
        elif args.command == "commit":
            code, output = commit(project, args.actor, args.message)
            print(output, file=sys.stderr if code else sys.stdout)
            return code
        elif args.command == "log":
            print(log(project, args.n))
        elif args.command == "open":
            print(json.dumps(open_items(project)))
        elif args.command == "next-id":
            print(next_id(project, args.kind))
        elif args.command == "tracker":
            print(json.dumps(write_tracker(project)))
        return 0
    except (VaultError, GitMissing, OSError) as exc:
        print(f"vault_ctl {args.command} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
