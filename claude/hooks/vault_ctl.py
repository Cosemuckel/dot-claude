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

Subcommands: ensure, status, diff, commit, log, open, next-id, new, tracker, queue, log-event, suggest,
wp-check, wp-ready, wp-set, roadmap, finish, session-start, prompt-check.

Schema 2 (this file's notes layer): optional note fields `depends_on`, `priority`, `milestone`, `write_scope`;
status `queued`; an append-only `events/events.jsonl`; a derived (never stored) ready/waiting queue; a
`.vault-schema` marker. Schema 1 notes stay valid because every new field is optional.

Schema 3 adds Milestones (`milestones/M<n>-slug.md`, each holding a `## WPs` work-package table) and a root
`ROADMAP.md` with a generated block. Milestone ids are `M<n>` (normal series M1.., fix/perf series M1000..); work
package ids are `WP<n>`, globally `M3.WP2`. `wp-check` validates the table and writes the `## Graph` block, `wp-ready`
lists startable WPs (dependencies done, write scopes disjoint), `wp-set` records WP status, `roadmap` regenerates the
roadmap block, `finish` closes a milestone and completes a T/I parent once all of its milestones are closed.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

VAULT_DIRNAME = "project-vault"
BRANCH = "obsidian"
LOCK_NAME = ".vault.lock"
SYNC_MARKER = ".vault-synced"  # legacy mtime marker (1.5.0); still ignored, no longer written
MANIFEST_NAME = ".vault-manifest.json"
MANIFEST_VERSION = 1
LOCK_LEASE_SECONDS = 120
NEW_LOCK_TIMEOUT = 120.0
STATUSES = ("new", "planned", "queued", "in-progress", "paused", "awaiting-feedback", "blocked", "done", "dropped")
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
SCHEMA_FILE = ".vault-schema"
VAULT_SCHEMA_VERSION = 3
MILESTONES_DIR = "milestones"
ROADMAP_PATH = "ROADMAP.md"
ROADMAP_START = "<!-- roadmap:start -->"
ROADMAP_END = "<!-- roadmap:end -->"
GRAPH_START = "<!-- graph:start -->"
GRAPH_END = "<!-- graph:end -->"
ROADMAP_SEED = (
    "# Roadmap\n\n"
    "Milestones and their dependencies. Write your own notes outside the generated block; Claude regenerates only\n"
    "the region between the markers.\n\n"
    f"{ROADMAP_START}\n{ROADMAP_END}\n"
)
M_ID = re.compile(r"M[1-9]\d*")
WP_ID = re.compile(r"WP[1-9]\d*")
M_FIX_BASE = 1000  # ids below are the normal series (build/audit); ids from here up are fix/perf
M_STATUSES = ("planned", "in-progress", "blocked", "done", "dropped")
M_TYPES = ("build", "audit", "perf", "fix")
M_DISSECTED = ("no", "yes")
WP_KINDS = ("build", "review", "read")
WP_DEPTHS = ("surface", "full")
WP_STATUSES = ("todo", "running", "done", "blocked", "dropped")
WP_COLUMNS = 8
WP_TITLE_MAX = 60
WP_CALLS_MAX = 6
WP_TABLE_HEADER = "| WP | title | kind | depth | deps | scope | calls | status |\n|---|---|---|---|---|---|---|---|\n"
EVENTS_PATH = "events/events.jsonl"
QUEUE_VIEW_PATH = "views/queue.md"
QUEUE_START = "<!-- queue:start -->"
QUEUE_END = "<!-- queue:end -->"
PRIORITIES = ("low", "normal", "high", "urgent")  # ascending urgency; a missing priority means normal
EVENT_ACTORS = ("user", "claude", "orchestrator", "agent", "scheduler", "migration")
SUGGEST_TASKS = ("classify", "summarize", "title")
SUGGEST_NOTE_ID = re.compile(r"[IT]-\d{4,6}(?:-[a-z0-9][a-z0-9-]{0,80})?")
SUGGEST_NOTE_BYTES = 65_536
SUGGEST_QUIET_CODES = {"disabled", "no_key", "no_note", "no_vault", "bad_id", "bad_task"}  # no network happened
QUEUE_ITEM_CAP = 40
QUEUE_PROBLEM_CAP = 20
DIAGRAM_NODE_CAP = 60
MIGRATION_MESSAGE = f"claude(migrate): vault schema {VAULT_SCHEMA_VERSION}"
# Environment variables that would redirect git away from the `-C <vault>` target.
GIT_ENV_STRIP = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"}

SEED_FILES = {
    ".gitignore": (
        ".obsidian/workspace*.json\n"
        ".obsidian/cache\n"
        ".trash/\n"
        f"{SYNC_MARKER}\n"
        f"{MANIFEST_NAME}*\n"
        f"{LOCK_NAME}*\n"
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


def _write_seed_files(vault: Path, fresh: bool = True) -> None:
    """Write missing seed files. Only a vault created right now is born at the current schema; an existing vault
    keeps its version until `migrate_vault` upgrades it, so seeding never dirties it with the marker."""
    vault.mkdir(parents=True, exist_ok=True)
    for name, text in SEED_FILES.items():
        target = vault / name
        if not target.exists():
            _write_text(target, text)
    if fresh:
        if not (vault / SCHEMA_FILE).exists():
            _write_text(vault / SCHEMA_FILE, f"{VAULT_SCHEMA_VERSION}\n")
        if not (vault / ROADMAP_PATH).exists():
            _write_text(vault / ROADMAP_PATH, ROADMAP_SEED)
        for folder in ("events", "views", MILESTONES_DIR):
            (vault / folder).mkdir(exist_ok=True)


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


def _scan_vault(vault: Path) -> dict[str, dict[str, Any]]:
    """Path -> {size, sha256} for every vault file outside the ignored Obsidian/git/bookkeeping paths."""
    files: dict[str, dict[str, Any]] = {}
    for root, dirs, names in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in {".obsidian", ".trash", ".git"}]
        for name in names:
            full = Path(root) / name
            rel = full.relative_to(vault).as_posix()
            if _ignored_for_detection(rel):
                continue
            digest = hashlib.sha256()
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
            files[rel] = {"size": full.stat().st_size, "sha256": digest.hexdigest()}
    return files


def _load_manifest(vault: Path) -> tuple[dict[str, dict[str, Any]] | None, str]:
    """Return (files, state) with state ok | missing | corrupt; files is None unless state is ok."""
    path = vault / MANIFEST_NAME
    if not path.exists():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data["files"]
        if data.get("version") != MANIFEST_VERSION or not isinstance(files, dict):
            raise ValueError("unsupported manifest")
        for rel, meta in files.items():
            if not (isinstance(rel, str) and isinstance(meta, dict) and isinstance(meta.get("size"), int)
                    and isinstance(meta.get("sha256"), str)):
                raise ValueError("malformed manifest entry")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, "corrupt"
    return files, "ok"


def _write_manifest(vault: Path) -> None:
    """Record the vault's current content as synced. Temp file + replace so a crash never leaves a torn manifest."""
    payload = json.dumps({"version": MANIFEST_VERSION, "files": _scan_vault(vault)}, sort_keys=True)
    final = vault / MANIFEST_NAME
    temp = vault / f"{MANIFEST_NAME}.tmp-{os.getpid()}"
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _retry_io(lambda: os.replace(temp, final))
    finally:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------
# ensure
# --------------------------------------------------------------------------------------

def ensure(project: Path) -> dict[str, Any]:
    """Idempotently make the vault exist, then apply the lazy schema migration.

    Returns {"state": ..., "vault": ..., optional "detail"}. States: existing, reattached, created, standalone,
    no-git, disabled, unavailable. `migrated` is set when this call upgraded the schema; `migration` explains a
    deferred or failed upgrade (the vault stays usable: schema 1 notes are valid schema 2 notes).
    """
    result = _ensure_vault(project)
    if result["state"] in {"existing", "reattached", "created", "standalone", "no-git"}:
        try:
            outcome = migrate_vault(Path(project).resolve())
        except (VaultError, GitMissing, OSError) as exc:
            outcome = f"failed: {exc}"
        if outcome == "applied":
            result["migrated"] = f"schema {VAULT_SCHEMA_VERSION}"
        elif outcome != "current":
            result["migration"] = outcome
    return result


def migrate_vault(project: Path) -> str:
    """Lazy upgrade to the current schema: add the version marker, the `events/`, `views/`, and `milestones/`
    folders, and `ROADMAP.md` when missing; no existing note is rewritten.

    Returns `current`, `applied`, or `deferred: <reason>`. Deferred while the vault holds uncommitted edits so the
    migration commit can never swallow user changes into Claude's history; it runs once the vault is clean.
    """
    vault = vault_path(project)
    mode = vault_mode(project)
    if mode == "missing" or _schema_version(vault) >= VAULT_SCHEMA_VERSION:
        return "current"
    if mode == "git" and _vault_branch(vault) != BRANCH:
        return f"deferred: vault HEAD is not {BRANCH!r}"
    with _VaultLock(vault / LOCK_NAME):
        if _schema_version(vault) >= VAULT_SCHEMA_VERSION:
            return "current"
        if _git_dirty(vault) if mode == "git" else _plain_dirty(vault)[0]:
            return "deferred: vault has uncommitted edits"
        _write_text(vault / SCHEMA_FILE, f"{VAULT_SCHEMA_VERSION}\n")
        if not (vault / ROADMAP_PATH).exists():
            _write_text(vault / ROADMAP_PATH, ROADMAP_SEED)
        for folder in ("events", "views", MILESTONES_DIR):
            (vault / folder).mkdir(exist_ok=True)
        if mode == "git":
            _commit_all(vault, MIGRATION_MESSAGE)
        else:
            _write_manifest(vault)
    return "applied"


def _schema_version(vault: Path) -> int:
    try:
        return int((vault / SCHEMA_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 1


def _ensure_vault(project: Path) -> dict[str, Any]:
    """Create or reattach the vault; `ensure` adds the migration step on top."""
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
            _write_seed_files(vault, fresh=not non_empty)
            if not non_empty:
                # Only a vault created right now starts synced; an existing one without a manifest stays dirty.
                _write_manifest(vault)
            return {**result, "state": "no-git", "detail": "git not found; change detection uses a content manifest"}

        if non_empty:
            _ensure_exclude(project)  # no-op when the host project is not a git repository
            return {**result, **_init_standalone(vault, fresh=False)}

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
        _ensure_exclude(project)  # unborn-HEAD host repos land here; non-git hosts are skipped inside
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


def _init_standalone(vault: Path, fresh: bool = True) -> dict[str, Any]:
    vault.mkdir(parents=True, exist_ok=True)
    init = _run_git(["init", "-q", "-b", BRANCH, str(vault)])
    if init.returncode != 0:
        init = _run_git(["init", "-q", str(vault)])
        if init.returncode != 0:
            return {"state": "unavailable", "detail": f"git init failed: {_git_error(init)}"}
        _vgit(vault, ["symbolic-ref", "HEAD", f"refs/heads/{BRANCH}"])
    _write_seed_files(vault, fresh=fresh)
    _commit_all(vault, BOOT_MESSAGE)
    return {"state": "standalone"}


# --------------------------------------------------------------------------------------
# status / diff / commit / log
# --------------------------------------------------------------------------------------

def _ignored_for_detection(rel: str) -> bool:
    """Paths whose changes never need keeper attention (Obsidian UI state, trash, bookkeeping)."""
    norm = rel.replace("\\", "/")
    first = norm.split("/", 1)[0]
    return (first in {".obsidian", ".trash", ".git"} or norm == SYNC_MARKER
            or norm.startswith(LOCK_NAME) or norm.startswith(MANIFEST_NAME))


def _plain_dirty(vault: Path) -> tuple[list[str], str]:
    """Dirty files in a no-git vault by comparing content with the manifest written at the last sync.

    A missing or corrupt manifest never reads as clean: every file is reported plus a sentinel entry, which
    stays until `commit` records a fresh manifest.
    """
    current = _scan_vault(vault)
    recorded, state = _load_manifest(vault)
    if recorded is None:
        return sorted(current) + [f"({MANIFEST_NAME} {state}: all files unsynced)"], state
    dirty = {rel for rel, meta in current.items() if recorded.get(rel) != meta}
    dirty |= set(recorded) - set(current)
    return sorted(dirty), state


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
        dirty, manifest_state = _plain_dirty(vault)
        return {"mode": "no-git", "dirty": dirty, "count": len(dirty), "now": now, "project_branch": "",
                "manifest": manifest_state}
    dirty = _git_dirty(vault)
    return {"mode": "git", "branch": _vault_branch(vault), "dirty": dirty, "count": len(dirty),
            "now": now, "project_branch": _project_branch(project)}


def diff(project: Path) -> str:
    """`git diff HEAD` (minus Obsidian UI state) plus untracked file names, capped at ~20KB."""
    project = Path(project).resolve()
    vault = vault_path(project)
    if vault_mode(project) != "git":
        info = status(project)
        return "no git history in this vault; files changed since the last sync:\n" + "\n".join(info["dirty"])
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


def _pid_alive(pid: int) -> bool:
    """Whether a process exists. Uncertain answers count as alive so a live lock is never reclaimed by mistake."""
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) would terminate the process on Windows, so query it instead.
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87  # only ERROR_INVALID_PARAMETER means "no such process"
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _retry_io(action, attempts: int = 40):
    """Run a file operation, retrying briefly on Windows sharing violations (scanners, concurrent readers)."""
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or attempt == attempts - 1:
                raise
            time.sleep(0.05)


def _create_exclusive(path: Path) -> int | None:
    """O_EXCL create; None when the name is taken. Windows reports a delete-pending name as PermissionError."""
    try:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    except PermissionError:
        if os.name != "nt":
            raise
        return None


class _VaultLock:
    """Cross-process lock: an O_EXCL-created file recording owner pid, token, and lease expiry.

    A lock is stale when its owner process is gone or its lease has expired. A lock file that stays unreadable
    for UNREADABLE_GRACE seconds (writer crashed mid-write) is stale too; this is timed on the contender's
    monotonic clock because file mtimes are not reliable on Windows. Stale locks are removed under a short-lived
    `.reclaim` guard that re-checks staleness, so a contender does not delete a lock another process just
    acquired. Release removes the file only while it still carries this holder's token.
    """

    UNREADABLE_GRACE = 10.0

    def __init__(self, path: Path, timeout: float = 10.0, lease: float = LOCK_LEASE_SECONDS):
        self.path = path
        self.timeout = timeout
        self.lease = lease
        self.token = uuid.uuid4().hex
        self.acquired = False
        self._unreadable_since: dict[Path, float] = {}

    @staticmethod
    def _read_owner(path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data.get("pid"), int) and isinstance(data.get("lease_until"), (int, float)):
                return data
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def _is_stale(self, path: Path) -> bool:
        owner = self._read_owner(path)
        if owner is None:
            first_seen = self._unreadable_since.setdefault(path, time.monotonic())
            return time.monotonic() - first_seen > self.UNREADABLE_GRACE
        self._unreadable_since.pop(path, None)
        if _pid_alive(owner["pid"]) and time.time() <= owner["lease_until"]:
            return False
        # The owner may have released normally and a new holder taken over while we were deciding, so
        # confirm the same lock is still in place now that its owner is known to be gone or expired.
        again = self._read_owner(path)
        return again is not None and again["pid"] == owner["pid"] and again.get("token") == owner.get("token")

    def _reclaim_if_stale(self) -> None:
        guard = self.path.with_name(self.path.name + ".reclaim")
        fd = _create_exclusive(guard)
        if fd is None:
            if guard.exists() and self._is_stale(guard):
                try:
                    guard.unlink(missing_ok=True)
                except OSError:
                    pass
            return
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "token": self.token, "lease_until": time.time() + 30}, handle)
        try:
            if self.path.exists() and self._is_stale(self.path):
                self.path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                _retry_io(lambda: guard.unlink(missing_ok=True))

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while True:
            fd = _create_exclusive(self.path)
            if fd is None:
                self._reclaim_if_stale()
                if time.monotonic() >= deadline:
                    raise VaultError("vault lock timed out; another vault operation may be running")
                time.sleep(0.05)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "token": self.token, "lease_until": time.time() + self.lease}, handle)
            self.acquired = True
            return self

    def __exit__(self, exc_type, exc, tb):
        if not self.acquired:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("token") == self.token:
                _retry_io(lambda: self.path.unlink(missing_ok=True))
        except (OSError, ValueError, AttributeError):
            pass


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
        with _VaultLock(vault / LOCK_NAME):
            _write_manifest(vault)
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


def _list_field(value: str) -> list[str]:
    """Items of an inline list (`["a", "[[b]]"]` or `a, b`); quotes, brackets, commas, and whitespace separate."""
    return re.findall(r"[^,\[\]\"'\s]+", value)


def _id_token(token: str) -> str:
    """`T-0007` from `T-0007` or a file stem such as `T-0007-fix-login`."""
    match = re.match(r"^([IT]-\d+)", token)
    return match.group(1) if match else token


def _clean_scope(entry: str) -> str:
    """Normalized path prefix: forward slashes, no `.`/empty segments; `.` means the whole project."""
    parts = [seg for seg in entry.replace("\\", "/").strip().split("/") if seg and seg != "."]
    return "/".join(parts) or "."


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
                "depends_on": [_id_token(t) for t in _list_field(meta.get("depends_on", ""))],
                "priority": meta.get("priority", "").strip().lower(),
                "milestone": meta.get("milestone", "").strip(),
                "write_scope": [_clean_scope(t) for t in _list_field(meta.get("write_scope", ""))],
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
        "next_milestone": next_milestone(vault_path(project)),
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


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-")
    return slug or "untitled"


def _resolve_parents(project: Path, parents: list[str]) -> list[str]:
    stems = {n["stem"]: n["stem"] for n in load_notes(project)}
    by_id = {n["id"]: n["stem"] for n in load_notes(project)}
    resolved: list[str] = []
    for token in parents:
        stem = stems.get(token) or by_id.get(token) or by_id.get("-".join(token.split("-")[:2]))
        if not stem:
            raise VaultError(f"--parent {token!r} does not match an existing note")
        resolved.append(stem)
    return resolved


def _validated_scopes(entries: list[str]) -> list[str]:
    scopes: list[str] = []
    for entry in entries:
        scope = _clean_scope(entry)
        if (".." in scope.split("/") or re.match(r"^[A-Za-z]:", entry) or entry.startswith(("/", "\\"))
                or not re.fullmatch(r"[\w.@+\-/]+", scope)):
            raise VaultError(f"--write-scope {entry!r} must be a relative path prefix of plain characters")
        scopes.append(scope)
    if len(scopes) > 10:
        raise VaultError("--write-scope accepts at most 10 entries")
    return list(dict.fromkeys(scopes))


def _resolve_dependencies(project: Path, tokens: list[str]) -> list[str]:
    known = {n["id"] for n in load_notes(project)}
    ids = [_id_token(t) for t in tokens]
    missing = [i for i in ids if i not in known]
    if missing:
        raise VaultError(f"--depends-on {missing[0]!r} does not match an existing note")
    return list(dict.fromkeys(ids))


def create_note(project: Path, kind: str, title: str, status: str, parents: list[str], source: str,
                depends_on: list[str] | None = None, priority: str = "", milestone: str = "",
                write_scope: list[str] | None = None) -> dict[str, Any]:
    """Atomically allocate the next ID and create the note: lock, id, temp file + replace, event, tracker, commit.

    Optional scheduling fields (`depends_on`, `priority`, `milestone`, `write_scope`) are written only when given.

    Refuses when the vault has uncommitted changes, because the commit would otherwise record user edits as
    Claude's; run `commit --actor user` first.
    """
    project = Path(project).resolve()
    vault = vault_path(project)
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        raise VaultError("vault is disabled")
    mode = vault_mode(project)
    if mode == "missing":
        raise VaultError("vault does not exist; run `ensure` first")
    if kind not in {"task", "issue"} or status not in STATUSES:
        raise VaultError("invalid --kind or --status")
    clean_title = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", title).split())[:120]
    if not clean_title:
        raise VaultError("title (-m) must not be empty")
    if mode == "git" and _vault_branch(vault) != BRANCH:
        raise VaultError(f"refusing to create: vault HEAD is not {BRANCH!r}")
    if priority and priority not in PRIORITIES:
        raise VaultError("--priority must be one of: " + ", ".join(PRIORITIES))
    if milestone and not re.fullmatch(r"[\w.\-]{1,40}", milestone):
        raise VaultError("--milestone must be 1-40 letters, digits, dots, dashes, or underscores")
    scopes = _validated_scopes(write_scope or [])
    now = time.strftime("%Y-%m-%dT%H:%M")
    with _VaultLock(vault / LOCK_NAME, timeout=NEW_LOCK_TIMEOUT):
        dirty = _git_dirty(vault) if mode == "git" else _plain_dirty(vault)[0]
        if dirty:
            raise VaultError("vault has uncommitted changes (" + ", ".join(dirty[:5])
                             + "); run `commit --actor user` first")
        parent_stems = _resolve_parents(project, parents)
        dependency_ids = _resolve_dependencies(project, depends_on or [])
        note_id = next_id(project, kind)
        folder = vault / ("issues" if kind == "issue" else "tasks")
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.glob(f"{note_id}*")):
            raise VaultError(f"id collision on {note_id}")
        final = folder / f"{note_id}-{_slugify(clean_title)}.md"
        parent_list = ", ".join(f'"[[{stem}]]"' for stem in parent_stems)
        started = now if status == "in-progress" else ""
        extra = ""
        if dependency_ids:
            extra += "depends_on: [" + ", ".join(f'"{d}"' for d in dependency_ids) + "]\n"
        if priority:
            extra += f"priority: {priority}\n"
        if milestone:
            extra += f"milestone: {milestone}\n"
        if scopes:
            extra += "write_scope: [" + ", ".join(f'"{s}"' for s in scopes) + "]\n"
        text = (f"---\ntype: {kind}\nid: {note_id}\ntitle: {clean_title}\nstatus: {status}\n"
                f"parents: [{parent_list}]\nrelated: []\n{extra}created: {now}\nstarted: {started}\nfinished:\n"
                f"branch: {_project_branch(project) if mode == 'git' else ''}\nsource: {source}\n---\n"
                f"## Problem\n## Plan\n## Children\n## User\n## Log\n"
                f"- {now} {'started' if started else 'created'}\n")
        temp = folder / f".{final.name}.tmp-{os.getpid()}"
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _retry_io(lambda: os.replace(temp, final))
        finally:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
        _append_event(vault, note_id, "created", "user" if source == "user" else "claude", "", status, clean_title)
        write_tracker(project)
        if mode == "git":
            _, commit_ref = _commit_all(vault, f"claude(new): {note_id} {clean_title}"[:300])
        else:
            _write_manifest(vault)
            commit_ref = "no-git-synced"
    return {"id": note_id, "path": final.relative_to(vault).as_posix(), "commit": commit_ref}


# --------------------------------------------------------------------------------------
# events and queue (schema 2)
# --------------------------------------------------------------------------------------

def _one_line(text: str, limit: int) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())[:limit]


def _append_event(vault: Path, entity: str, event_type: str, actor: str, previous: str, new: str,
                  summary: str) -> dict[str, str]:
    """Append one JSON line to the events log. The caller holds the vault lock, which also serializes event ids."""
    path = vault / EVENTS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    lead = ""
    if path.exists():
        data = path.read_bytes()
        count = sum(1 for line in data.splitlines() if line.strip())
        lead = "" if not data or data.endswith(b"\n") else "\n"  # repair a torn final line from a crashed writer
    event = {"id": f"E-{count + 1:06d}", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "entity": entity, "type": event_type, "actor": actor, "from": previous, "to": new,
             "summary": _one_line(summary, 200)}
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(lead + json.dumps(event) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return event


def _write_under_lock(project: Path, message: str, mutate) -> str:
    """Run `mutate(vault)` under the vault lock, then commit it with `message`.

    Unlike `new`, this does not refuse a dirty vault: when the vault already held uncommitted edits the change is
    left for the operation's final commit (returns `deferred`) so user edits are never committed as Claude's.
    """
    project = Path(project).resolve()
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        raise VaultError("vault is disabled")
    mode = vault_mode(project)
    vault = vault_path(project)
    if mode == "missing":
        raise VaultError("vault does not exist; run `ensure` first")
    if mode == "git" and _vault_branch(vault) != BRANCH:
        raise VaultError(f"refusing to write: vault HEAD is not {BRANCH!r}")
    with _VaultLock(vault / LOCK_NAME, timeout=NEW_LOCK_TIMEOUT):
        was_clean = not (_git_dirty(vault) if mode == "git" else _plain_dirty(vault)[0])
        mutate(vault)
        if not was_clean:
            return "deferred"
        if mode == "git":
            return _commit_all(vault, message[:300])[1]
        _write_manifest(vault)
        return "no-git-synced"


def log_event(project: Path, entity: str, event_type: str, actor: str, previous: str, new: str,
              summary: str) -> dict[str, Any]:
    project = Path(project).resolve()
    if entity not in {n["id"] for n in load_notes(project)}:
        raise VaultError(f"--entity {entity!r} does not match an existing note id")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", event_type):
        raise VaultError("--type must be lowercase letters, digits, and dashes")
    if actor not in EVENT_ACTORS:
        raise VaultError("--actor must be one of: " + ", ".join(EVENT_ACTORS))
    if any(value and value not in STATUSES for value in (previous, new)):
        raise VaultError("--from/--to must be a status: " + ", ".join(STATUSES))
    if not _one_line(summary, 200):
        raise VaultError("summary (-m) must not be empty")
    written: list[dict[str, str]] = []
    commit_ref = _write_under_lock(
        project, f"claude(event): {entity} {event_type}",
        lambda vault: written.append(_append_event(vault, entity, event_type, actor, previous, new, summary)))
    return {"event": written[0]["id"], "commit": commit_ref}


# --------------------------------------------------------------------------------------
# suggest: advisory cloud triage of one note (read-only apart from one event)
# --------------------------------------------------------------------------------------

def _is_link(path: Path) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))


def _find_note_file(vault: Path, token: str) -> Path | None:
    """The one issues/ or tasks/ markdown file named `token` (an id or a full stem); never follows links."""
    if _is_link(vault):
        return None
    root = Path(os.path.realpath(vault))
    for folder in ("issues", "tasks"):
        directory = vault / folder
        if not directory.is_dir() or _is_link(directory):
            continue
        for entry in sorted(directory.glob("*.md")):
            if entry.stem != token and not entry.stem.startswith(token + "-"):
                continue
            if _is_link(entry) or not entry.is_file():
                continue
            try:
                Path(os.path.realpath(entry)).relative_to(root)
            except ValueError:
                continue
            return entry
    return None


def _suggest_event(project: Path, note_id: str, results: dict[str, dict[str, Any]], latency_ms: int) -> None:
    """One `cloud.suggest` event: id, tasks, providers, ok flags, codes, cached, latency; never content or keys."""
    parts = [f"{task}:{'ok' if r['ok'] else 'fail'}:{r['provider'] or '-'}:{r['code']}:{'c' if r['cached'] else 'n'}"
             for task, r in results.items()]
    summary = f"suggest {' '.join(parts)} {latency_ms}ms"
    _write_under_lock(project, f"claude(event): {note_id} cloud.suggest",
                      lambda vault: _append_event(vault, note_id, "cloud.suggest", "claude", "", "", summary))


def suggest(project: Path, token: str, task: str) -> dict[str, Any]:
    """Advisory classify/summarize/title of one note via cloud_infer. Never raises; failures are `ok: false` data.

    Reads only the named note under issues/ or tasks/. The one write is a `cloud.suggest` event, skipped when no
    network call could have happened (cloud off, no key, no note, no vault) so an unconfigured kit leaves the vault
    untouched. The output is untrusted model text; callers must treat it as advisory data.
    """
    def failure(code: str) -> dict[str, Any]:
        return {"id": token, "ok": False, "code": code, "results": {}}

    if not SUGGEST_NOTE_ID.fullmatch(token or ""):
        return failure("bad_id")
    if task != "all" and task not in SUGGEST_TASKS:
        return failure("bad_task")
    try:
        project = Path(project).resolve()
        if vault_mode(project) == "missing":
            return failure("no_vault")
        note = _find_note_file(vault_path(project), token)
        if note is None:
            return failure("no_note")
        with open(note, "rb") as handle:
            text = handle.read(SUGGEST_NOTE_BYTES).decode("utf-8", errors="replace")
        try:
            hooks_dir = str(Path(__file__).resolve().parent)
            if hooks_dir not in sys.path:
                sys.path.insert(0, hooks_dir)
            import cloud_infer
        except ImportError:
            return failure("net_error")
        results: dict[str, dict[str, Any]] = {}
        latency = 0
        for name in (SUGGEST_TASKS if task == "all" else (task,)):
            outcome = cloud_infer.infer(name, text)
            latency += int(outcome.get("latency_ms") or 0)
            results[name] = {"ok": bool(outcome.get("ok")), "provider": outcome.get("provider"),
                             "code": str(outcome.get("code") or "net_error"), "cached": bool(outcome.get("cached")),
                             "result": outcome.get("result") if outcome.get("ok") else None}
        if any(r["code"] not in SUGGEST_QUIET_CODES for r in results.values()):
            try:
                _suggest_event(project, _id_token(note.stem), results, latency)
            except (VaultError, GitMissing, OSError):
                pass  # the advisory output is still valid without its audit event
        return {"id": token, "ok": any(r["ok"] for r in results.values()), "results": results}
    except Exception:
        return failure("net_error")


def _scope_segments(scope: str) -> list[str]:
    return [] if scope == "." else scope.casefold().split("/")


def _scopes_overlap(first: list[str], second: list[str]) -> bool:
    """True when two write scopes may touch the same path. An empty scope is unknown, so it conflicts with all."""
    if not first or not second:
        return True
    for left in first:
        for right in second:
            a, b = _scope_segments(left), _scope_segments(right)
            size = min(len(a), len(b))
            if a[:size] == b[:size]:
                return True
    return False


def _find_cycles(deps: dict[str, list[str]]) -> list[list[str]]:
    """Groups of note ids that depend on each other, directly or transitively (ids absent from `deps` ignored)."""
    reach: dict[str, set[str]] = {}
    for start in deps:
        seen: set[str] = set()
        stack = [d for d in deps[start] if d in deps]
        while stack:
            node = stack.pop()
            if node not in seen:
                seen.add(node)
                stack.extend(d for d in deps[node] if d in deps and d not in seen)
        reach[start] = seen
    groups: list[list[str]] = []
    assigned: set[str] = set()
    for node in sorted(n for n in deps if n in reach[n]):
        if node not in assigned:
            group = sorted({node} | {m for m in reach[node] if node in reach[m]})
            assigned.update(group)
            groups.append(group)
    return groups


def compute_queue(notes: list[dict[str, Any]]) -> dict[str, Any]:
    """Derive `ready | waiting-dependency | waiting-conflict` for every `queued` note; nothing is stored.

    A dependency is satisfied only by status `done`. Cyclic and missing dependencies keep a note waiting and are
    listed under `problems`. Candidates are taken by priority then id; each conflicts with in-progress notes and
    with earlier-ready notes when their write scopes overlap or either scope is empty (serial execution).
    """
    by_id = {n["id"]: n for n in notes}
    deps = {n["id"]: n["depends_on"] for n in notes}
    problems = [f"{n['id']} depends on missing {d}" for n in notes for d in n["depends_on"] if d not in by_id]
    cycles = _find_cycles(deps)
    problems += ["cycle: " + " -> ".join(group + group[:1]) for group in cycles]
    cyclic = {i for group in cycles for i in group}
    active = [n for n in notes if n["status"] == "in-progress"]
    rank = {name: index for index, name in enumerate(PRIORITIES)}
    queued = sorted((n for n in notes if n["status"] == "queued"),
                    key=lambda n: (-rank.get(n["priority"], rank["normal"]), n["id"]))
    rows: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    for note in queued:
        reasons = ["cycle"] if note["id"] in cyclic else []
        for dep in note["depends_on"]:
            if dep not in by_id:
                reasons.append(f"missing {dep}")
            elif by_id[dep]["status"] != "done":
                reasons.append(f"waits {dep} ({by_id[dep]['status']})")
        if reasons:
            derived = "waiting-dependency"
        else:
            blockers = [o["id"] for o in active + accepted
                        if o["id"] != note["id"] and _scopes_overlap(note["write_scope"], o["write_scope"])]
            if blockers:
                derived, reasons = "waiting-conflict", [f"conflicts {b}" for b in blockers[:3]]
            else:
                derived = "ready"
                accepted.append(note)
        rows.append({"id": note["id"], "stem": note["stem"], "derived": derived,
                     "priority": note["priority"] or "normal", "milestone": note["milestone"], "reasons": reasons})
    counts = {name: sum(1 for r in rows if r["derived"] == name)
              for name in ("ready", "waiting-dependency", "waiting-conflict")}
    return {"queue": rows, "active": [n["id"] for n in active], "counts": counts, "problems": problems}


def _splice_block(existing: str | None, start: str, end: str, block: str, header: str) -> str:
    """Replace the text between two markers (inclusive), or append the block when the markers are absent."""
    text = (existing if existing is not None else header).replace("\r\n", "\n")
    first, last = text.find(start), text.find(end)
    if first >= 0 and last > first:
        text = text[:first] + block + text[last + len(end):]
    else:
        text = text.rstrip("\n") + "\n\n" + block + "\n"
    return text if text.endswith("\n") else text + "\n"


def render_queue_view(notes: list[dict[str, Any]], result: dict[str, Any]) -> str:
    """Marker-delimited block: a Mermaid dependency DAG (prerequisite --> dependent) and the derived queue."""
    by_id = {n["id"]: n for n in notes}
    involved = {n["id"] for n in notes if n["depends_on"] or n["status"] in {"queued", "in-progress"}}
    involved |= {d for n in notes for d in n["depends_on"] if d in by_id}
    shown = sorted(involved)[:DIAGRAM_NODE_CAP]

    def node(note_id: str) -> str:
        return re.sub(r"\W", "_", note_id)

    lines = ["```mermaid", "flowchart LR"]
    for note_id in shown:
        title = re.sub(r"[^A-Za-z0-9 ._:/-]", "", by_id[note_id]["title"])[:40].strip()
        lines.append(f'  {node(note_id)}["{note_id} {title} ({by_id[note_id]["status"]})"]')
    for note_id in shown:
        for dep in by_id[note_id]["depends_on"]:
            if dep in by_id and dep in shown:
                lines.append(f"  {node(dep)} --> {node(note_id)}")
            elif dep not in by_id:
                label = re.sub(r"[^A-Za-z0-9._:/-]", "", dep)
                lines.append(f'  X_{node(dep)}["{label} (missing)"] --> {node(note_id)}')
    lines.append("```")
    lines += ["", "Queue (derived; not stored):"]
    for row in result["queue"][:QUEUE_ITEM_CAP]:
        extra = ", ".join(x for x in (row["priority"], row["milestone"]) if x)
        why = f" - {'; '.join(row['reasons'])}" if row["reasons"] else ""
        lines.append(f"1. [[{row['stem']}]] **{row['derived']}** ({extra}){why}")
    if not result["queue"]:
        lines.append("- empty")
    if result["active"]:
        lines += ["", "In progress: " + ", ".join(result["active"])]
    if result["problems"]:
        lines += ["", "Problems:"] + [f"- {p}" for p in result["problems"][:QUEUE_PROBLEM_CAP]]
    return f"{QUEUE_START}\n" + "\n".join(lines) + f"\n{QUEUE_END}"


def queue_report(project: Path, write_view: bool) -> dict[str, Any]:
    """Bounded queue report; `write_view` also regenerates only the marked region of `views/queue.md`."""
    project = Path(project).resolve()
    notes = load_notes(project)
    result = compute_queue(notes)
    report: dict[str, Any] = {
        "counts": result["counts"], "active": result["active"],
        "queue": [{k: r[k] for k in ("id", "derived", "priority", "milestone", "reasons")}
                  for r in result["queue"][:QUEUE_ITEM_CAP]],
        "problems": result["problems"][:QUEUE_PROBLEM_CAP],
    }
    if len(result["queue"]) > QUEUE_ITEM_CAP:
        report["queue_truncated"] = len(result["queue"]) - QUEUE_ITEM_CAP
    if len(result["problems"]) > QUEUE_PROBLEM_CAP:
        report["problems_truncated"] = len(result["problems"]) - QUEUE_PROBLEM_CAP
    if write_view:
        block = render_queue_view(notes, result)

        def write(vault: Path) -> None:
            target = vault / QUEUE_VIEW_PATH
            existing = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
            _write_text(target, _splice_block(existing, QUEUE_START, QUEUE_END, block, "# Queue\n"))

        report["view"] = QUEUE_VIEW_PATH
        report["commit"] = _write_under_lock(project, "claude(queue): refresh queue view", write)
    return report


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
# milestones and work packages (schema 3)
# --------------------------------------------------------------------------------------

def _m_num(mid: str) -> int:
    return int(mid[1:]) if M_ID.fullmatch(mid) else 10 ** 9


def _wp_num(row: dict[str, Any]) -> int:
    return int(row["id"][2:]) if WP_ID.fullmatch(row["id"]) else 10 ** 9


def _split_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").rstrip("\n").split("\n")


def _join_lines(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _section_bounds(lines: list[str], heading: str) -> tuple[int, int] | None:
    """(heading index, index after the section) of the `## ` section named `heading`, or None."""
    for index, line in enumerate(lines):
        if line.strip() == heading:
            end = index + 1
            while end < len(lines) and not lines[end].startswith("## "):
                end += 1
            return index, end
    return None


def _replace_section_body(text: str, heading: str, body: list[str]) -> str:
    lines = _split_lines(text)
    bounds = _section_bounds(lines, heading)
    if bounds is not None:
        lines[bounds[0] + 1:bounds[1]] = body
    else:
        anchor = _section_bounds(lines, "## User")
        if anchor is not None:
            lines[anchor[0]:anchor[0]] = [heading] + body
        else:
            lines += [heading] + body
    return _join_lines(lines)


def _append_to_section(text: str, heading: str, line: str) -> str:
    lines = _split_lines(text)
    bounds = _section_bounds(lines, heading)
    if bounds is None:
        lines += [heading, line]
    else:
        end = bounds[1]
        while end - 1 > bounds[0] and not lines[end - 1].strip():
            end -= 1
        lines.insert(end, line)
    return _join_lines(lines)


def _set_frontmatter(text: str, key: str, value: str) -> str:
    """Set one single-line frontmatter field, adding it before the closing `---` when absent."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        raise VaultError("note has no frontmatter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise VaultError("note frontmatter is not terminated")
    new_line = f"{key}: {value}".rstrip()
    for index in range(1, end):
        if re.match(rf"^{re.escape(key)}:", lines[index]):
            lines[index] = new_line
            return "\n".join(lines)
    lines.insert(end, new_line)
    return "\n".join(lines)


def _split_cell_list(cell: str) -> list[str]:
    return [] if cell in {"", "-"} else [part.strip() for part in cell.split(",") if part.strip()]


def _parse_wp_table(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Rows of the `## WPs` table plus format errors. Header and separator rows are skipped."""
    lines = _split_lines(text)
    bounds = _section_bounds(lines, "## WPs")
    if bounds is None:
        return [], ["missing `## WPs` section"]
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for number, line in enumerate(lines[bounds[0] + 1:bounds[1]], start=bounds[0] + 2):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        body = stripped[1:]
        if body.endswith("|"):
            body = body[:-1]
        cells = [cell.strip() for cell in body.split("|")]
        if cells[0].lower() == "wp" or all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            continue
        if len(cells) != WP_COLUMNS:
            errors.append(f"line {number}: WP row has {len(cells)} columns, expected {WP_COLUMNS} "
                          "(WP | title | kind | depth | deps | scope | calls | status)")
            continue
        rows.append({"id": cells[0], "title": cells[1], "kind": cells[2], "depth": cells[3],
                     "deps": _split_cell_list(cells[4]), "scope_entries": _split_cell_list(cells[5]),
                     "scope": [_clean_scope(e) for e in _split_cell_list(cells[5])],
                     "calls_raw": cells[6], "status": cells[7], "line": number})
    return rows, errors


def _read_milestones(vault: Path) -> list[dict[str, Any]]:
    directory = vault / MILESTONES_DIR
    result: list[dict[str, Any]] = []
    if _is_link(vault) or not directory.is_dir() or _is_link(directory):
        return result
    for path in sorted(directory.glob("*.md")):
        if _is_link(path) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta = parse_frontmatter(text)
        rows, parse_errors = _parse_wp_table(text)
        result.append({
            "stem": path.stem, "path": path, "id": meta.get("id") or path.stem.split("-")[0],
            "title": meta.get("title") or path.stem, "status": meta.get("status") or "planned",
            "mtype": meta.get("mtype", ""), "dissected": meta.get("dissected") or "no",
            "parents": _wikilinks(meta.get("parents", "")), "depends_on": _list_field(meta.get("depends_on", "")),
            "rows": rows, "parse_errors": parse_errors, "text": text,
        })
    return result


def _find_milestone(milestones: list[dict[str, Any]], mid: str) -> dict[str, Any]:
    if not M_ID.fullmatch(mid):
        raise VaultError(f"{mid!r} is not a milestone id (expected M<n> with n >= 1, e.g. M3)")
    found = [m for m in milestones if m["id"] == mid]
    if not found:
        raise VaultError(f"milestone {mid} not found in {MILESTONES_DIR}/")
    if len(found) > 1:
        raise VaultError(f"milestone id {mid} is used by several files: " + ", ".join(m["stem"] for m in found))
    return found[0]


def _validate_milestone(m: dict[str, Any], milestones: list[dict[str, Any]]) -> list[str]:
    """Specific, actionable problems of one milestone and its WP table; an empty list means valid."""
    mid = m["id"]
    errors: list[str] = []
    ids = {x["id"] for x in milestones}
    if not M_ID.fullmatch(mid):
        errors.append(f"{m['stem']}: id {mid!r} must match M<n> with n >= 1 and no zero padding (e.g. M3)")
    else:
        if not (m["stem"] == mid or m["stem"].startswith(mid + "-")):
            errors.append(f"{mid}: file name {m['stem']}.md must start with '{mid}-'")
        if sum(1 for x in milestones if x["id"] == mid) > 1:
            errors.append(f"{mid}: id is used by more than one file in {MILESTONES_DIR}/")
        if m["mtype"] in M_TYPES:
            if int(mid[1:]) < M_FIX_BASE and m["mtype"] not in {"build", "audit"}:
                errors.append(f"{mid}: ids below M{M_FIX_BASE} are the normal series, so mtype must be build or audit "
                              f"(got {m['mtype']}); fix and perf milestones use ids M{M_FIX_BASE} and up")
            elif int(mid[1:]) >= M_FIX_BASE and m["mtype"] not in {"perf", "fix"}:
                errors.append(f"{mid}: ids from M{M_FIX_BASE} up are the fix/perf series, so mtype must be perf or fix "
                              f"(got {m['mtype']})")
    if m["mtype"] not in M_TYPES:
        errors.append(f"{mid}: mtype {m['mtype']!r} must be one of: " + ", ".join(M_TYPES))
    if m["status"] not in M_STATUSES:
        errors.append(f"{mid}: status {m['status']!r} must be one of: " + ", ".join(M_STATUSES))
    if m["dissected"] not in M_DISSECTED:
        errors.append(f"{mid}: dissected {m['dissected']!r} must be no or yes")
    for dep in m["depends_on"]:
        if not M_ID.fullmatch(dep):
            errors.append(f"{mid}: depends_on entry {dep!r} is not a milestone id (expected M<n>)")
        elif dep == mid:
            errors.append(f"{mid}: depends_on lists itself")
        elif dep not in ids:
            errors.append(f"{mid}: depends_on unknown milestone {dep}")
    for group in _find_cycles({x["id"]: x["depends_on"] for x in milestones}):
        if mid in group:
            errors.append(f"{mid}: milestone dependency cycle: " + " -> ".join(group + group[:1]))
    errors += [f"{mid}: {problem}" for problem in m["parse_errors"]]
    errors += _validate_wps(m)
    return errors


def _validate_wps(m: dict[str, Any]) -> list[str]:
    mid = m["id"]
    rows = m["rows"]
    errors: list[str] = []
    if not rows and not m["parse_errors"]:
        return [f"{mid}: the `## WPs` table has no rows"]
    seen: set[str] = set()
    valid_ids: set[str] = set()
    for row in rows:
        wid = row["id"]
        tag = f"{mid}.{wid}"
        if not WP_ID.fullmatch(wid):
            errors.append(f"{mid}: WP id {wid!r} (line {row['line']}) must match WP<n> with n >= 1 and no zero padding")
        elif wid in seen:
            errors.append(f"{mid}: duplicate WP id {wid} (line {row['line']})")
        else:
            valid_ids.add(wid)
        seen.add(wid)
        if not row["title"] or len(row["title"]) > WP_TITLE_MAX:
            errors.append(f"{tag}: title must be 1-{WP_TITLE_MAX} characters (got {len(row['title'])})")
        if row["kind"] not in WP_KINDS:
            errors.append(f"{tag}: kind {row['kind']!r} must be one of: " + ", ".join(WP_KINDS))
        if row["depth"] not in WP_DEPTHS:
            errors.append(f"{tag}: depth {row['depth']!r} must be one of: " + ", ".join(WP_DEPTHS))
        if row["kind"] == "build" and row["depth"] != "surface":
            errors.append(f"{tag}: a build WP must have depth surface (got {row['depth']}); only review/read WPs use full")
        if row["status"] not in WP_STATUSES:
            errors.append(f"{tag}: status {row['status']!r} must be one of: " + ", ".join(WP_STATUSES))
        if not re.fullmatch(r"[1-9]\d*", row["calls_raw"]) or int(row["calls_raw"]) > WP_CALLS_MAX:
            errors.append(f"{tag}: calls {row['calls_raw']!r} must be an integer from 1 to {WP_CALLS_MAX}")
        for dep in row["deps"]:
            if not WP_ID.fullmatch(dep):
                errors.append(f"{tag}: deps entry {dep!r} must be a WP id (WP<n>), or '-' for none")
        for entry, scope in zip(row["scope_entries"], row["scope"]):
            if (".." in scope.split("/") or re.match(r"^[A-Za-z]:", entry) or entry.startswith(("/", "\\"))
                    or not re.fullmatch(r"[\w.@+\-/]+", scope)):
                errors.append(f"{tag}: scope entry {entry!r} must be a relative path prefix of plain characters, or '-'")
    structural = False
    for row in rows:
        for dep in row["deps"]:
            if not WP_ID.fullmatch(dep):
                structural = True
            elif dep == row["id"]:
                errors.append(f"{mid}.{row['id']}: depends on itself")
                structural = True
            elif dep not in valid_ids:
                errors.append(f"{mid}.{row['id']}: depends on unknown WP {dep}")
                structural = True
    graph = {r["id"]: [d for d in r["deps"] if d in valid_ids and d != r["id"]] for r in rows if r["id"] in valid_ids}
    for group in _find_cycles(graph):
        errors.append(f"{mid}: WP dependency cycle: " + " -> ".join(group + group[:1]))
        structural = True
    if structural or len(valid_ids) != len(rows) or not rows:
        return errors
    if m["mtype"] == "audit":
        if not any(r["kind"] == "review" and r["depth"] == "full" for r in rows):
            errors.append(f"{mid}: an audit milestone needs at least one review WP with depth full")
    elif m["mtype"] in {"build", "perf", "fix"}:
        depended_on = {d for r in rows for d in r["deps"]}
        sinks = [r for r in rows if r["id"] not in depended_on]
        if len(sinks) != 1:
            errors.append(f"{mid}: expected exactly one final WP that nothing depends on, found {len(sinks)} "
                          f"({', '.join(r['id'] for r in sinks)}); end the graph in a single review/full WP "
                          "that depends on every build WP")
        else:
            final = sinks[0]
            if final["kind"] != "review" or final["depth"] != "full":
                errors.append(f"{mid}.{final['id']}: the final WP must be kind review with depth full "
                              f"(got {final['kind']}/{final['depth']})")
            by_id = {r["id"]: r for r in rows}
            ancestors: set[str] = set()
            stack = list(final["deps"])
            while stack:
                node = stack.pop()
                if node not in ancestors:
                    ancestors.add(node)
                    stack.extend(by_id[node]["deps"])
            missing = [r["id"] for r in rows if r["id"] != final["id"] and r["id"] not in ancestors]
            if missing:
                errors.append(f"{mid}.{final['id']}: the final review must depend (directly or transitively) on every "
                              "other WP; missing: " + ", ".join(missing))
    return errors


def _render_graph_block(rows: list[dict[str, Any]]) -> list[str]:
    """Deterministic Mermaid block for a WP table (prerequisite --> dependent); same rows give identical lines."""
    def node(wp_id: str) -> str:
        return re.sub(r"\W", "_", wp_id)

    ordered = sorted(rows, key=lambda r: (_wp_num(r), r["id"]))
    known = {r["id"] for r in ordered}
    lines = [GRAPH_START, "```mermaid", "flowchart TD"]
    if not ordered:
        lines.append('  empty["no WPs"]')
    for row in ordered:
        label = re.sub(r"[^A-Za-z0-9 ._:/-]", "", row["title"])[:40].strip()
        lines.append(f'  {node(row["id"])}["{row["id"]} {label} ({row["kind"]}/{row["depth"]}, {row["status"]})"]')
    for row in ordered:
        for dep in dict.fromkeys(row["deps"]):
            if dep in known:
                lines.append(f"  {node(dep)} --> {node(row['id'])}")
    lines += ["```", GRAPH_END]
    return lines


def _with_graph(text: str) -> str:
    rows, _ = _parse_wp_table(text)
    return _replace_section_body(text, "## Graph", _render_graph_block(rows))


def _milestone_problems(milestones: list[dict[str, Any]]) -> list[str]:
    ids = {m["id"] for m in milestones}
    problems = [f"{m['id']} depends on unknown {d}" for m in milestones for d in m["depends_on"]
                if M_ID.fullmatch(d) and d not in ids]
    problems += ["cycle: " + " -> ".join(g + g[:1]) for g in _find_cycles({m["id"]: m["depends_on"] for m in milestones})]
    return problems


def next_milestone(vault: Path) -> dict[str, str] | None:
    """The in-progress milestone to resume, else the lowest-numbered planned one whose dependencies are all done."""
    milestones = _read_milestones(vault)
    status_of = {m["id"]: m["status"] for m in milestones}
    candidates = [m for m in milestones if m["status"] in {"planned", "in-progress"}
                  and all(status_of.get(d) == "done" for d in m["depends_on"])]
    if not candidates:
        return None
    best = min(candidates, key=lambda m: (m["status"] != "in-progress", _m_num(m["id"]), m["stem"]))
    return {"id": best["id"], "status": best["status"], "title": best["title"]}


def _next_milestone_id(milestones: list[dict[str, Any]], series: str) -> str:
    numbers = [int(m["id"][1:]) for m in milestones if M_ID.fullmatch(m["id"])]
    if series == "fix":
        return f"M{max([n for n in numbers if n >= M_FIX_BASE], default=M_FIX_BASE - 1) + 1}"
    following = max([n for n in numbers if n < M_FIX_BASE], default=0) + 1
    if following >= M_FIX_BASE:
        raise VaultError(f"the normal milestone series is exhausted (M{M_FIX_BASE - 1} is the last id)")
    return f"M{following}"


def create_milestone(project: Path, title: str, status: str, parents: list[str], series: str, mtype: str,
                     depends_on: list[str]) -> dict[str, Any]:
    """Allocate the next id in `series` (normal M1.. or fix M1000..), create `milestones/M<n>-slug.md`, and link it
    from each parent's `## Children`. Same lock/dirty/commit discipline as `create_note`."""
    project = Path(project).resolve()
    vault = vault_path(project)
    if os.environ.get("CLAUDE_VAULT_DISABLE") == "1":
        raise VaultError("vault is disabled")
    mode = vault_mode(project)
    if mode == "missing":
        raise VaultError("vault does not exist; run `ensure` first")
    if status not in M_STATUSES:
        raise VaultError("milestone --status must be one of: " + ", ".join(M_STATUSES))
    if series not in {"normal", "fix"}:
        raise VaultError("--series must be normal or fix")
    mtype = mtype or ("build" if series == "normal" else "fix")
    allowed = ("build", "audit") if series == "normal" else ("perf", "fix")
    if mtype not in allowed:
        raise VaultError(f"--series {series} accepts --mtype {' or '.join(allowed)} (got {mtype})")
    clean_title = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", title).split())[:120]
    if not clean_title:
        raise VaultError("title (-m) must not be empty")
    if mode == "git" and _vault_branch(vault) != BRANCH:
        raise VaultError(f"refusing to create: vault HEAD is not {BRANCH!r}")
    now = time.strftime("%Y-%m-%dT%H:%M")
    with _VaultLock(vault / LOCK_NAME, timeout=NEW_LOCK_TIMEOUT):
        dirty = _git_dirty(vault) if mode == "git" else _plain_dirty(vault)[0]
        if dirty:
            raise VaultError("vault has uncommitted changes (" + ", ".join(dirty[:5])
                             + "); run `commit --actor user` first")
        parent_stems = _resolve_parents(project, parents)
        milestones = _read_milestones(vault)
        known = {m["id"] for m in milestones}
        dependency_ids = list(dict.fromkeys(depends_on))
        for dep in dependency_ids:
            if not M_ID.fullmatch(dep) or dep not in known:
                raise VaultError(f"--depends-on {dep!r} is not an existing milestone id (M<n>)")
        mid = _next_milestone_id(milestones, series)
        folder = vault / MILESTONES_DIR
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.glob(f"{mid}-*")) or (folder / f"{mid}.md").exists():
            raise VaultError(f"id collision on {mid}")
        stem = f"{mid}-{_slugify(clean_title)}"
        final = folder / f"{stem}.md"
        parent_list = ", ".join(f'"[[{p}]]"' for p in parent_stems)
        dep_list = ", ".join(f'"{d}"' for d in dependency_ids)
        text = (f"---\ntype: milestone\nid: {mid}\ntitle: {clean_title}\nstatus: {status}\nmtype: {mtype}\n"
                f"parents: [{parent_list}]\ndepends_on: [{dep_list}]\ndissected: no\ncreated: {now}\n"
                f"started: {now if status == 'in-progress' else ''}\nfinished:\n---\n"
                f"## Scope\n## WPs\n{WP_TABLE_HEADER}## Graph\n## User\n## Log\n- {now} created\n")
        temp = folder / f".{final.name}.tmp-{os.getpid()}"
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _retry_io(lambda: os.replace(temp, final))
        finally:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
        for parent in parent_stems:
            parent_file = _find_note_file(vault, parent)
            if parent_file is not None:
                parent_text = parent_file.read_text(encoding="utf-8", errors="replace")
                _write_text(parent_file, _append_to_section(parent_text, "## Children", f"- [[{stem}]]"))
        _append_event(vault, mid, "created", "claude", "", status, clean_title)
        write_tracker(project)
        if mode == "git":
            _, commit_ref = _commit_all(vault, f"claude(new): {mid} {clean_title}"[:300])
        else:
            _write_manifest(vault)
            commit_ref = "no-git-synced"
    return {"id": mid, "path": final.relative_to(vault).as_posix(), "commit": commit_ref}


def wp_check(project: Path, mid: str, write: bool) -> dict[str, Any]:
    """Validate one milestone; with `write` and no errors, regenerate its `## Graph` block (no-op when identical)."""
    project = Path(project).resolve()
    vault = vault_path(project)
    milestones = _read_milestones(vault)
    milestone = _find_milestone(milestones, mid)
    errors = _validate_milestone(milestone, milestones)
    result: dict[str, Any] = {"id": mid, "ok": not errors, "errors": errors, "wps": len(milestone["rows"])}
    if write and not errors:
        outcome: list[str] = []

        def mutate(locked_vault: Path) -> None:
            fresh = _find_milestone(_read_milestones(locked_vault), mid)
            updated = _with_graph(fresh["text"])
            if updated == fresh["text"].replace("\r\n", "\n"):
                outcome.append("unchanged")
            else:
                _write_text(fresh["path"], updated)
                outcome.append("written")

        commit_ref = _write_under_lock(project, f"claude(wp-check): {mid} graph", mutate)
        result["graph"] = outcome[0]
        result["commit"] = commit_ref
    return result


def wp_ready(project: Path, mid: str) -> tuple[list[dict[str, Any]], str]:
    """Startable WPs of a valid milestone: status todo, every dependency done, and a write scope disjoint from every
    running WP and every earlier startable WP. An empty scope is unknown and therefore runs alone."""
    milestones = _read_milestones(vault_path(Path(project).resolve()))
    milestone = _find_milestone(milestones, mid)
    errors = _validate_milestone(milestone, milestones)
    if errors:
        raise VaultError(f"{mid} has {len(errors)} validation error(s); run `wp-check {mid}`. First: {errors[0]}")
    if milestone["status"] in {"done", "dropped"}:
        return [], f"{mid} is {milestone['status']}"
    status_of = {m["id"]: m["status"] for m in milestones}
    waiting = [d for d in milestone["depends_on"] if status_of.get(d) != "done"]
    if waiting:
        return [], f"{mid} waits for milestone(s): " + ", ".join(waiting)
    rows = sorted(milestone["rows"], key=_wp_num)
    wp_status = {r["id"]: r["status"] for r in rows}
    claimed = [r for r in rows if r["status"] == "running"]
    ready: list[dict[str, Any]] = []
    for row in rows:
        if row["status"] != "todo" or any(wp_status[d] != "done" for d in row["deps"]):
            continue
        if any(_scopes_overlap(row["scope"], other["scope"]) for other in claimed):
            continue
        claimed.append(row)
        ready.append({"id": f"{mid}.{row['id']}", "wp": row["id"], "title": row["title"], "kind": row["kind"],
                      "depth": row["depth"], "scope": row["scope"], "calls": int(row["calls_raw"])})
    return ready, ""


def _rewrite_wp_status(text: str, wp_id: str, status: str) -> tuple[str, str]:
    """Return (new text, previous status) with the last cell of the `wp_id` row replaced; raises when absent."""
    lines = _split_lines(text)
    bounds = _section_bounds(lines, "## WPs")
    if bounds is not None:
        for index in range(bounds[0] + 1, bounds[1]):
            stripped = lines[index].strip()
            if not stripped.startswith("|"):
                continue
            body = stripped[1:]
            if body.endswith("|"):
                body = body[:-1]
            cells = [cell.strip() for cell in body.split("|")]
            if len(cells) == WP_COLUMNS and cells[0] == wp_id:
                previous = cells[-1]
                cells[-1] = status
                lines[index] = "| " + " | ".join(cells) + " |"
                return _join_lines(lines), previous
    raise VaultError(f"WP {wp_id} not found in the `## WPs` table")


def wp_set(project: Path, targets: list[str], status: str) -> dict[str, Any]:
    """Set the status of one or more `M<n>.WP<k>` work packages. A planned milestone becomes in-progress when one of
    its WPs starts running or completes. All targets are validated before any file is written."""
    if status not in WP_STATUSES:
        raise VaultError("--status must be one of: " + ", ".join(WP_STATUSES))
    if not targets:
        raise VaultError("wp-set needs at least one M<n>.WP<k> id")
    grouped: dict[str, list[str]] = {}
    for target in targets:
        match = re.fullmatch(rf"({M_ID.pattern})\.({WP_ID.pattern})", target)
        if not match:
            raise VaultError(f"{target!r} is not a work package id (expected M<n>.WP<k>, e.g. M3.WP2)")
        if match.group(2) not in grouped.setdefault(match.group(1), []):
            grouped[match.group(1)].append(match.group(2))
    changes: list[dict[str, str]] = []
    now = time.strftime("%Y-%m-%dT%H:%M")

    def mutate(vault: Path) -> None:
        milestones = _read_milestones(vault)
        pending: list[tuple[Path, str, list[dict[str, str]]]] = []
        for mid, wps in grouped.items():
            milestone = _find_milestone(milestones, mid)
            if milestone["parse_errors"]:
                raise VaultError(f"{mid}: {milestone['parse_errors'][0]}")
            text = milestone["text"].replace("\r\n", "\n")
            local: list[dict[str, str]] = []
            for wp in wps:
                text, previous = _rewrite_wp_status(text, wp, status)
                local.append({"id": f"{mid}.{wp}", "from": previous, "to": status})
                text = _append_to_section(text, "## Log", f"- {now} {wp} {status}")
            if status in {"running", "done"} and milestone["status"] == "planned":
                text = _set_frontmatter(text, "status", "in-progress")
                text = _set_frontmatter(text, "started", now)
                text = text if text.endswith("\n") else text + "\n"
            pending.append((milestone["path"], _with_graph(text), local))
        for path, text, local in pending:
            _write_text(path, text)
            for change in local:
                _append_event(vault, change["id"], "wp-status", "claude", change["from"], change["to"],
                              f"{change['id']} {change['from']} -> {change['to']}")
            changes.extend(local)

    commit_ref = _write_under_lock(project, f"claude(wp-set): {','.join(targets)} {status}"[:300], mutate)
    return {"changed": changes, "commit": commit_ref}


def _roadmap_cell(text: str) -> str:
    return _one_line(text, 60).replace("|", "/")


def render_roadmap_block(milestones: list[dict[str, Any]]) -> str:
    """Marker-delimited roadmap block: a Mermaid milestone dependency graph and a status table. Deterministic."""
    ordered = sorted(milestones, key=lambda m: (_m_num(m["id"]), m["stem"]))
    shown = ordered[:DIAGRAM_NODE_CAP]
    known = {m["id"] for m in shown}

    def node(mid: str) -> str:
        return re.sub(r"\W", "_", mid)

    lines = ["```mermaid", "flowchart LR"]
    if not shown:
        lines.append('  empty["no milestones"]')
    for m in shown:
        label = re.sub(r"[^A-Za-z0-9 ._:/-]", "", m["title"])[:40].strip()
        lines.append(f'  {node(m["id"])}["{m["id"]} {label} ({m["status"]})"]')
    for m in shown:
        for dep in dict.fromkeys(m["depends_on"]):
            if dep in known:
                lines.append(f"  {node(dep)} --> {node(m['id'])}")
    lines += ["```", "", "| id | title | mtype | status | deps | WPs | sources |", "|---|---|---|---|---|---|---|"]
    for m in ordered:
        done = sum(1 for r in m["rows"] if r["status"] == "done")
        lines.append(f"| [[{m['stem']}]] | {_roadmap_cell(m['title'])} | {m['mtype'] or '-'} | {m['status']} | "
                     f"{', '.join(m['depends_on']) or '-'} | {done}/{len(m['rows'])} | "
                     f"{', '.join(f'[[{p}]]' for p in m['parents']) or '-'} |")
    return f"{ROADMAP_START}\n" + "\n".join(lines) + f"\n{ROADMAP_END}"


def _refresh_roadmap(vault: Path, milestones: list[dict[str, Any]]) -> bool:
    """Regenerate only the marked region of ROADMAP.md; user prose outside it is preserved. True when changed."""
    target = vault / ROADMAP_PATH
    existing = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") if target.exists() else None
    updated = _splice_block(existing, ROADMAP_START, ROADMAP_END, render_roadmap_block(milestones), "# Roadmap\n")
    if updated == existing:
        return False
    _write_text(target, updated)
    return True


def _sync_parents(project: Path, vault: Path, milestones: list[dict[str, Any]]) -> list[str]:
    """Mark a task/issue `done` once it has milestones and all of them are done or dropped (at least one done)."""
    completed: list[str] = []
    now = time.strftime("%Y-%m-%dT%H:%M")
    for note in load_notes(project):
        if note["status"] in DONE_STATUSES:
            continue
        children = [m for m in milestones if any(p == note["stem"] or _id_token(p) == note["id"] for p in m["parents"])]
        if not children or any(m["status"] not in DONE_STATUSES for m in children) \
                or not any(m["status"] == "done" for m in children):
            continue
        path = _find_note_file(vault, note["stem"])
        if path is None:
            continue
        text = _set_frontmatter(path.read_text(encoding="utf-8", errors="replace"), "status", "done")
        text = _set_frontmatter(text, "finished", now)
        _write_text(path, _append_to_section(text, "## Log", f"- {now} done (all milestones done)"))
        _append_event(vault, note["id"], "completed", "claude", note["status"], "done", "all milestones done")
        completed.append(note["id"])
    if completed:
        write_tracker(project)
    return completed


def roadmap_report(project: Path, write: bool) -> dict[str, Any]:
    """Milestone summary; `write` also regenerates the ROADMAP.md block and completes fully finished parents."""
    project = Path(project).resolve()
    vault = vault_path(project)
    milestones = _read_milestones(vault)
    report: dict[str, Any] = {
        "milestones": [{"id": m["id"], "status": m["status"], "mtype": m["mtype"],
                        "wps": f"{sum(1 for r in m['rows'] if r['status'] == 'done')}/{len(m['rows'])}"}
                       for m in sorted(milestones, key=lambda m: (_m_num(m["id"]), m["stem"]))],
        "next": next_milestone(vault),
        "problems": _milestone_problems(milestones)[:QUEUE_PROBLEM_CAP],
    }
    if write:
        outcome: dict[str, Any] = {}

        def mutate(locked_vault: Path) -> None:
            fresh = _read_milestones(locked_vault)
            outcome["changed"] = _refresh_roadmap(locked_vault, fresh)
            outcome["parents_done"] = _sync_parents(project, locked_vault, fresh)

        report["commit"] = _write_under_lock(project, "claude(roadmap): refresh roadmap", mutate)
        report["roadmap"] = ROADMAP_PATH
        report["written"] = outcome["changed"]
        report["parents_done"] = outcome["parents_done"]
    return report


def finish_milestone(project: Path, mid: str, status: str) -> dict[str, Any]:
    """Close a milestone as `done` (valid table, every WP done or dropped, and the final review WP done) or `dropped`;
    then refresh ROADMAP.md and complete any parent whose milestones are all closed."""
    project = Path(project).resolve()
    if status not in {"done", "dropped"}:
        raise VaultError("finish --status must be done or dropped")
    outcome: dict[str, Any] = {}
    now = time.strftime("%Y-%m-%dT%H:%M")

    def mutate(vault: Path) -> None:
        milestones = _read_milestones(vault)
        milestone = _find_milestone(milestones, mid)
        previous = milestone["status"]
        if previous in DONE_STATUSES:
            raise VaultError(f"{mid} is already {previous}")
        if status == "done":
            errors = _validate_milestone(milestone, milestones)
            if errors:
                raise VaultError(f"{mid} is not valid ({len(errors)} error(s)); run `wp-check {mid}`. First: {errors[0]}")
            open_wps = [r["id"] for r in milestone["rows"] if r["status"] not in {"done", "dropped"}]
            if open_wps:
                raise VaultError(f"{mid} cannot be done while WPs are open: " + ", ".join(open_wps))
            depended_on = {d for r in milestone["rows"] for d in r["deps"]}
            finals = [r for r in milestone["rows"] if r["kind"] == "review" and r["depth"] == "full"
                      and (r["id"] not in depended_on or milestone["mtype"] == "audit")]
            if not any(r["status"] == "done" for r in finals):
                raise VaultError(f"{mid} cannot be done until its final review/full WP is done (verification PASS)")
        text = _set_frontmatter(milestone["text"], "status", status)
        text = _set_frontmatter(text, "finished", now)
        text = _append_to_section(text, "## Log", f"- {now} {status}")
        _write_text(milestone["path"], text)
        _append_event(vault, mid, "completed" if status == "done" else "dropped", "claude", previous, status,
                      f"{mid} {status}")
        fresh = _read_milestones(vault)
        _refresh_roadmap(vault, fresh)
        outcome["parents_done"] = _sync_parents(project, vault, fresh)

    commit_ref = _write_under_lock(project, f"claude(finish): {mid} {status}", mutate)
    return {"id": mid, "status": status, "parents_done": outcome.get("parents_done", []), "commit": commit_ref}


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
    if info.get("migration"):
        lines.append(f"MIGRATION: {info['migration']}")
    if current["count"]:
        lines.append("DIRTY: " + ", ".join(current["dirty"][:8]) + (" ..." if current["count"] > 8 else ""))
    for item in items[:OPEN_LINE_CAP]:
        parents = ",".join(item["parents"]) or "-"
        lines.append(f"OPEN: {item['id']} {item['status']} {item['title']} (parents: {parents})")
    if len(items) > OPEN_LINE_CAP:
        lines.append(f"OPEN: ... +{len(items) - OPEN_LINE_CAP} more")
    upcoming = summary.get("next_milestone")
    if upcoming:
        lines.append(f"NEXT-M: {upcoming['id']} {upcoming['status']} {upcoming['title']}")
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

def _csv(value: str) -> list[str]:
    return [item for item in value.split(",") if item]


def _build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False everywhere: the vault guard matches literal flags, so `--pro` must not mean `--project`.
    parser = argparse.ArgumentParser(prog="vault_ctl.py", description="Project vault controller.", allow_abbrev=False)
    parser.add_argument("--project", help="project directory (default: CLAUDE_PROJECT_DIR, then cwd)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, allow_abbrev=False)

    add("ensure")
    add("status")
    add("diff")
    commit_p = add("commit")
    commit_p.add_argument("--actor", required=True, choices=["user", "claude"])
    commit_p.add_argument("-m", "--message")
    log_p = add("log")
    log_p.add_argument("-n", type=int, default=10)
    add("open")
    id_p = add("next-id")
    id_p.add_argument("kind", choices=["issue", "task"])
    new_p = add("new")
    new_p.add_argument("--kind", required=True, choices=["issue", "task", "milestone"])
    new_p.add_argument("-m", "--title", required=True, help="note title")
    new_p.add_argument("--status", default=None, choices=list(STATUSES),
                       help="default in-progress (planned for a milestone)")
    new_p.add_argument("--series", default="normal", choices=["normal", "fix"],
                       help="milestone id series: normal (M1..) or fix (M1000..)")
    new_p.add_argument("--mtype", default=None, choices=list(M_TYPES), help="milestone type")
    new_p.add_argument("--parent", action="append", default=[], help="parent note id or file stem (repeatable)")
    new_p.add_argument("--source", default="claude", choices=["claude", "user"])
    new_p.add_argument("--depends-on", type=_csv, default=[], help="comma-separated prerequisite note ids")
    new_p.add_argument("--priority", choices=list(PRIORITIES))
    new_p.add_argument("--milestone", default="")
    new_p.add_argument("--write-scope", type=_csv, default=[], help="comma-separated relative path prefixes")
    add("tracker")
    queue_p = add("queue")
    queue_p.add_argument("--write-view", action="store_true", help="regenerate the marked region of views/queue.md")
    event_p = add("log-event")
    event_p.add_argument("--entity", required=True, help="existing note id")
    event_p.add_argument("--type", required=True, help="event type, e.g. started, queued, completed")
    event_p.add_argument("--actor", required=True, choices=list(EVENT_ACTORS))
    event_p.add_argument("--from", dest="from_status", default="", help="previous status")
    event_p.add_argument("--to", dest="to_status", default="", help="new status")
    event_p.add_argument("-m", "--summary", required=True)
    suggest_p = add("suggest")
    suggest_p.add_argument("note_id", help="note id such as T-0007 (optionally with its slug)")
    suggest_p.add_argument("--task", default="all", help="classify, summarize, title, or all (default)")
    check_p = add("wp-check")
    check_p.add_argument("milestone", help="milestone id such as M3")
    check_p.add_argument("--write", action="store_true", help="write the generated ## Graph block when valid")
    ready_p = add("wp-ready")
    ready_p.add_argument("milestone", help="milestone id such as M3")
    set_p = add("wp-set")
    set_p.add_argument("targets", type=_csv, help="comma-separated work package ids such as M3.WP1,M3.WP2")
    set_p.add_argument("--status", required=True, choices=list(WP_STATUSES))
    roadmap_p = add("roadmap")
    roadmap_p.add_argument("--write", action="store_true", help="regenerate the marked region of ROADMAP.md")
    finish_p = add("finish")
    finish_p.add_argument("milestone", help="milestone id such as M3")
    finish_p.add_argument("--status", default="done", choices=["done", "dropped"])
    add("session-start")
    add("prompt-check")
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
    if args.command == "suggest":
        print(json.dumps(suggest(project, args.note_id, args.task)))
        return 0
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
        elif args.command == "new" and args.kind == "milestone":
            if args.priority or args.milestone or args.write_scope:
                raise VaultError("--priority, --milestone, and --write-scope do not apply to --kind milestone")
            print(json.dumps(create_milestone(
                project, args.title, args.status or "planned", args.parent, args.series, args.mtype or "",
                args.depends_on)))
        elif args.command == "new":
            print(json.dumps(create_note(
                project, args.kind, args.title, args.status or "in-progress", args.parent, args.source,
                depends_on=args.depends_on, priority=args.priority or "", milestone=args.milestone,
                write_scope=args.write_scope)))
        elif args.command == "wp-check":
            result = wp_check(project, args.milestone, args.write)
            print(json.dumps(result))
            if not result["ok"]:
                print(f"vault_ctl wp-check failed: {len(result['errors'])} error(s)", file=sys.stderr)
                for problem in result["errors"]:
                    print(f"  - {problem}", file=sys.stderr)
                return 1
        elif args.command == "wp-ready":
            ready, note = wp_ready(project, args.milestone)
            print(json.dumps(ready))
            if note:
                print(f"vault_ctl wp-ready: {note}", file=sys.stderr)
        elif args.command == "wp-set":
            print(json.dumps(wp_set(project, args.targets, args.status)))
        elif args.command == "roadmap":
            print(json.dumps(roadmap_report(project, args.write)))
        elif args.command == "finish":
            print(json.dumps(finish_milestone(project, args.milestone, args.status)))
        elif args.command == "tracker":
            print(json.dumps(write_tracker(project)))
        elif args.command == "queue":
            print(json.dumps(queue_report(project, args.write_view)))
        elif args.command == "log-event":
            print(json.dumps(log_event(project, args.entity, args.type, args.actor, args.from_status,
                                       args.to_status, args.summary)))
        return 0
    except (VaultError, GitMissing, OSError) as exc:
        print(f"vault_ctl {args.command} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
