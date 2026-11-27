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

Subcommands: ensure, status, diff, commit, log, open, new-m, dissect, m-set, wp-check, wp-ready, wp-set, roadmap,
finish, session-start, prompt-check.

Schema 4 (current): `ROADMAP.md` is the single source of the project plan. Everything is plain markdown that this file
reads and rewrites as a pure text transform (all writes go through `_write_under_lock`):

    # Roadmap
    <your prose; never touched>
    <!-- milestones:start -->   one table row per milestone: id | title | mtype | status | depends_on | scope | WPs
    <!-- milestones:end -->
    <!-- matrix:start -->       generated dependency matrix (`x` = row depends on column)
    <!-- matrix:end -->
    <!-- M3:start -->           appended by `dissect M3`, one block per dissected milestone, never reordered:
    ## M3 <title>                `### WPs` (work-package table), `### Graph` (generated Mermaid), `### Log`
    <!-- M3:end -->

Milestone ids are `M<n>` (normal series M1.., fix/perf series M1000..); work-package ids are `WP<n>`, globally
`M3.WP2`. `new-m` adds a list row, `dissect` appends the empty block, `m-set` moves a milestone between planned,
in-progress, and blocked, `wp-check` validates one milestone and writes its graph, `wp-ready` lists startable WPs
(dependencies done, write scopes disjoint), `wp-set` records WP status, `roadmap` summarizes and refreshes the
generated parts, `finish` closes a milestone as done or dropped. The WPs column and the matrix are refreshed by every
command that writes, so running one twice leaves the file byte-identical. Unbalanced or duplicate markers make every
write command fail loudly with the offending line number.

Older schemas: `migrate_vault` upgrades schema 1-3 vaults in one step. Schema 3 kept milestones as
`milestones/M<n>-slug.md` files; they are folded into `ROADMAP.md` and moved (never deleted) to
`archive/schema3/milestones/`. Old `tasks/`, `issues/`, `views/`, and `events/` files stay in place as read-only
history that no command reads.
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
DIFF_CAP_BYTES = 20_000
OPEN_LINE_CAP = 10
GIT_TIMEOUT = 30
BOOT_MESSAGE = "claude(boot): initialize vault"
IDENTITY_ARGS = ["-c", "user.name=claude-vault", "-c", "user.email=claude-vault@localhost"]
USER_AUTHOR = "vault-user <vault-user@local>"
DONE_STATUSES = {"done", "dropped"}
SCHEMA_FILE = ".vault-schema"
VAULT_SCHEMA_VERSION = 4
ROADMAP_PATH = "ROADMAP.md"
LIST_START = "<!-- milestones:start -->"
LIST_END = "<!-- milestones:end -->"
MATRIX_START = "<!-- matrix:start -->"
MATRIX_END = "<!-- matrix:end -->"
GRAPH_START = "<!-- graph:start -->"
GRAPH_END = "<!-- graph:end -->"
LEGACY_MILESTONES_DIR = "milestones"  # schema 3 milestone files, folded into ROADMAP.md by the 3 -> 4 migration
LEGACY_ARCHIVE_DIR = "archive/schema3/milestones"
LEGACY_ROADMAP_START = "<!-- roadmap:start -->"  # schema 3 generated region, replaced by the list and matrix
LEGACY_ROADMAP_END = "<!-- roadmap:end -->"
M_ID = re.compile(r"M[1-9]\d*")
WP_ID = re.compile(r"WP[1-9]\d*")
M_FIX_BASE = 1000  # ids below are the normal series (build/audit); ids from here up are fix/perf
M_STATUSES = ("planned", "in-progress", "blocked", "done", "dropped")
M_SETTABLE_STATUSES = ("planned", "in-progress", "blocked")  # done/dropped only through `finish`
M_TYPES = ("build", "audit", "perf", "fix")
M_TITLE_MAX = 120
LIST_COLUMNS = 7
LIST_HEADER = ["| id | title | mtype | status | depends_on | scope | WPs |", "|---|---|---|---|---|---|---|"]
WP_KINDS = ("build", "review", "read")
WP_DEPTHS = ("surface", "full")
WP_STATUSES = ("todo", "running", "done", "blocked", "dropped")
WP_COLUMNS = 8
WP_TITLE_MAX = 60
WP_CALLS_MAX = 6
WP_TABLE_HEADER = ["| WP | title | kind | depth | deps | scope | calls | status |", "|---|---|---|---|---|---|---|---|"]
EVENTS_PATH = "events/events.jsonl"
PROBLEM_CAP = 20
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
        "Describe the project here. This prose is yours to edit.\n"
    ),
    "Inbox.md": (
        "# Inbox\n\n"
        "Add free-text bullets under `user-new`. Claude turns each one into a roadmap milestone (or answers it) and\n"
        "moves it to `processed`. A bullet that starts with `? ` is waiting for your clarification.\n\n"
        "## user-new\n\n"
        "## processed\n"
    ),
}

ROADMAP_PROSE = (
    "# Roadmap\n\n"
    "Milestones and their dependencies. Edit the table cells and write your own notes anywhere outside the generated\n"
    "markers; Claude refreshes only the WPs column and the dependency matrix.\n"
)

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

def _roadmap_seed() -> str:
    """The roadmap of a vault born at the current schema: prose plus an empty list and matrix, exactly as
    `_Roadmap.refresh` would render them (so the first write changes nothing else)."""
    lines = _split_lines(ROADMAP_PROSE) + [""] + _render_list([]) + [""] + _render_matrix([])
    return _join_lines(lines)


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
            _write_text(vault / ROADMAP_PATH, _roadmap_seed())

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
    """Lazy upgrade of a schema 1-3 vault to the current schema in one step (see `_migrate_to_current`).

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
        _migrate_to_current(vault)
        if mode == "git":
            _commit_all(vault, MIGRATION_MESSAGE)
        else:
            _write_manifest(vault)
    return "applied"


def _migrate_to_current(vault: Path) -> None:
    """Fold schema 3 milestone files into `ROADMAP.md` and move them to `archive/schema3/milestones/`.

    The new roadmap text is built and validated in memory and the archive target is checked before anything is
    written, so a failure leaves the vault as it was. A roadmap that already has the milestone list markers is
    left alone (idempotent); only the schema marker is raised. `tasks/`, `issues/`, `views/`, `events/`, and
    `Overview.md` are never touched.
    """
    roadmap = vault / ROADMAP_PATH
    existing = None
    if roadmap.is_file() and not _is_link(roadmap):
        existing = roadmap.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    legacy_dir = vault / LEGACY_MILESTONES_DIR
    has_legacy = legacy_dir.is_dir() and not _is_link(legacy_dir)
    text = None
    if existing is None or LIST_START not in existing:
        legacy = _read_legacy_milestones(legacy_dir) if has_legacy else []
        text = _migrated_roadmap_text(existing, legacy)
        archive = vault / LEGACY_ARCHIVE_DIR
        if has_legacy and any(legacy_dir.iterdir()) and archive.exists():
            raise VaultError(f"{LEGACY_ARCHIVE_DIR}/ already exists; move it aside so the schema 3 milestones can be archived")
    if text is not None:
        if has_legacy:
            if any(legacy_dir.iterdir()):
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(legacy_dir), str(archive))
            else:
                legacy_dir.rmdir()
        _write_text(roadmap, text)
    _write_text(vault / SCHEMA_FILE, f"{VAULT_SCHEMA_VERSION}\n")


def _read_legacy_milestones(directory: Path) -> list[dict[str, Any]]:
    """Fields of every schema 3 milestone file: frontmatter, the first `## Scope` line, and the `## WPs` / `## Log`
    section bodies (blank lines dropped)."""
    result: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        if _is_link(path) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta = parse_frontmatter(text)
        lines = _split_lines(text)

        def body(heading: str) -> list[str]:
            bounds = _section_bounds(lines, heading)
            return [] if bounds is None else [ln for ln in lines[bounds[0] + 1:bounds[1]] if ln.strip()]

        scope_lines = body("## Scope")
        rows, _ = _parse_wp_table(lines, _section_bounds(lines, "## WPs"))
        result.append({
            "stem": path.stem, "id": meta.get("id") or path.stem.split("-")[0],
            "title": _cell(meta.get("title") or path.stem, M_TITLE_MAX), "status": meta.get("status") or "planned",
            "mtype": meta.get("mtype", ""), "depends_on": _list_field(meta.get("depends_on", "")),
            "scope": _cell(scope_lines[0], 120) if scope_lines else "-",
            "wp_lines": body("## WPs"), "log_lines": body("## Log"),
            "dissected": meta.get("dissected") == "yes" or bool(rows),
        })
    return result


def _migrated_roadmap_text(existing: str | None, legacy: list[dict[str, Any]]) -> str:
    """New roadmap text: the user's prose around the old generated region, then the milestone list, the matrix, and
    one block per dissected milestone. The old Mermaid region is dropped."""
    ordered = sorted(legacy, key=lambda m: (_m_num(m["id"]), m["stem"]))
    now = time.strftime("%Y-%m-%dT%H:%M")
    base = existing if existing is not None else ROADMAP_PROSE
    first, last = base.find(LEGACY_ROADMAP_START), base.find(LEGACY_ROADMAP_END)
    if first >= 0 and last > first:
        before, after = base[:first].rstrip("\n"), base[last + len(LEGACY_ROADMAP_END):].strip("\n")
    else:
        before, after = base.rstrip("\n"), ""
    lines = _split_lines(before or ROADMAP_PROSE) + [""] + _render_list(ordered) + [""] + _render_matrix(ordered)
    if after:
        lines += [""] + _split_lines(after)
    for m in ordered:
        if m["dissected"] and M_ID.fullmatch(m["id"]):
            wp_lines = m["wp_lines"] if any(ln.lstrip().startswith("|") for ln in m["wp_lines"]) else list(WP_TABLE_HEADER)
            log_lines = m["log_lines"] + [f"- {now} migrated from {LEGACY_ARCHIVE_DIR}/{m['stem']}.md"]
            rows, _ = _parse_wp_table(wp_lines, (-1, len(wp_lines)))
            lines += [""] + _block_lines(m["id"], m["title"], wp_lines, _render_graph_block(rows), log_lines)
    return _Roadmap(_join_lines(lines)).refreshed_text()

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
# frontmatter, inbox, events, and shared helpers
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

def _list_field(value: str) -> list[str]:
    """Items of an inline list (`["a", "[[b]]"]` or `a, b`); quotes, brackets, commas, and whitespace separate."""
    return re.findall(r"[^,\[\]\"'\s]+", value)

def _clean_scope(entry: str) -> str:
    """Normalized path prefix: forward slashes, no `.`/empty segments; `.` means the whole project."""
    parts = [seg for seg in entry.replace("\\", "/").strip().split("/") if seg and seg != "."]
    return "/".join(parts) or "."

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

def _is_link(path: Path) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))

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

def _write_under_lock(project: Path, message, mutate) -> str:
    """Run `mutate(vault)` under the vault lock, then commit it with `message`.

    A dirty vault is not refused: when it already held uncommitted edits the change is left for the next commit
    (returns `deferred`) so user edits are never committed as Claude's. `message` may be a callable, evaluated after
    `mutate` runs, for commit messages that need an id the mutation allocates.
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
            return _commit_all(vault, (message() if callable(message) else message)[:300])[1]
        _write_manifest(vault)
        return "no-git-synced"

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

# --------------------------------------------------------------------------------------
# ROADMAP.md: milestone list, matrix, per-milestone blocks (schema 4)
# --------------------------------------------------------------------------------------

_MARKER_LINE = re.compile(r"^<!-- ([A-Za-z]\w*):(start|end) -->$")
_MILESTONE_LIKE = re.compile(r"M\d+")


def _m_num(mid: str) -> int:
    return int(mid[1:]) if M_ID.fullmatch(mid) else 10 ** 9


def _wp_num(row: dict[str, Any]) -> int:
    return int(row["id"][2:]) if WP_ID.fullmatch(row["id"]) else 10 ** 9


def _split_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").rstrip("\n").split("\n")


def _join_lines(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _cell(text: str, limit: int) -> str:
    """One table cell: control characters and runs of whitespace collapse, `|` becomes `/`, capped at `limit`."""
    return _one_line(text, limit).replace("|", "/")


def _split_cell_list(cell: str) -> list[str]:
    return [] if cell in {"", "-"} else [part.strip() for part in cell.split(",") if part.strip()]


def _split_row(stripped: str) -> list[str]:
    body = stripped[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [cell.strip() for cell in body.split("|")]


def _ends_section(line: str) -> bool:
    return line.startswith(("## ", "### ", "<!-- M"))


def _section_bounds(lines: list[str], heading: str, lo: int = 0, hi: int | None = None) -> tuple[int, int] | None:
    """(heading index, index after the section) of the section named `heading` inside lines[lo:hi], or None. A
    section ends at the next `## ` or `### ` heading, a milestone block marker, or `hi`."""
    hi = len(lines) if hi is None else hi
    for index in range(lo, hi):
        if lines[index].strip() == heading:
            end = index + 1
            while end < hi and not _ends_section(lines[end]):
                end += 1
            return index, end
    return None


def _parse_wp_table(lines: list[str], bounds: tuple[int, int] | None) -> tuple[list[dict[str, Any]], list[str]]:
    """Rows of a work-package table section plus format errors. Header and separator rows are skipped."""
    if bounds is None:
        return [], ["missing `### WPs` section"]
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for number, line in enumerate(lines[bounds[0] + 1:bounds[1]], start=bounds[0] + 2):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = _split_row(stripped)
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


def _render_row(row: dict[str, Any], wps: str | None = None) -> str:
    deps = ",".join(row["depends_on"]) or "-"
    return (f"| {row['id']} | {row['title']} | {row['mtype']} | {row['status']} | {deps} | "
            f"{row.get('scope') or '-'} | {wps or row.get('wps_raw') or '0/0'} |")


def _render_list(rows: list[dict[str, Any]]) -> list[str]:
    return [LIST_START, *LIST_HEADER, *(_render_row(row) for row in rows), LIST_END]


def _render_matrix(milestones: list[dict[str, Any]]) -> list[str]:
    """Deterministic dependency matrix: rows and columns in ascending id order, `x` = row depends on column."""
    ordered = sorted(milestones, key=lambda m: (_m_num(m["id"]), m["id"]))
    shown = ordered[:DIAGRAM_NODE_CAP]
    lines = [MATRIX_START, "## Dependency matrix"]
    if not shown:
        lines.append("_No milestones yet._")
    else:
        ids = [m["id"] for m in shown]
        lines.append("| | " + " | ".join(ids) + " |")
        lines.append("|---|" + "---|" * len(ids))
        for m in shown:
            deps = set(m["depends_on"])
            lines.append(f"| {m['id']} | " + " | ".join("x" if other in deps else "." for other in ids) + " |")
        if len(ordered) > len(shown):
            lines += ["", f"_Showing the first {len(shown)} of {len(ordered)} milestones._"]
    lines.append(MATRIX_END)
    return lines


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


def _block_lines(mid: str, title: str, wp_lines: list[str], graph_lines: list[str], log_lines: list[str]) -> list[str]:
    return [f"<!-- {mid}:start -->", f"## {mid} {title}", "### WPs", *wp_lines, "### Graph", *graph_lines,
            "### Log", *log_lines, f"<!-- {mid}:end -->"]


class _Roadmap:
    """ROADMAP.md held as lines. Every edit is a pure text transform; the caller writes the result once under the
    vault lock. Marker structure (list, matrix, per-milestone blocks) is validated on construction and again by
    `require_valid`, which every write path calls so a damaged file fails loudly instead of being rewritten."""

    def __init__(self, text: str) -> None:
        self.lines = _split_lines(text)
        self.original = _join_lines(self.lines)
        self.errors: list[str] = []
        self.spans: dict[str, tuple[int, int]] = {}
        self._scan()

    def _scan(self) -> None:
        errors: list[str] = []
        spans: dict[str, tuple[int, int]] = {}
        opened: dict[str, int] = {}
        for index, line in enumerate(self.lines):
            match = _MARKER_LINE.match(line.strip())
            if not match:
                continue
            name, kind = match.groups()
            number = index + 1
            if name not in {"milestones", "matrix"}:
                if not _MILESTONE_LIKE.fullmatch(name):
                    continue  # unrelated comment markers, such as the generated graph region
                if not M_ID.fullmatch(name):
                    errors.append(f"line {number}: marker `{name}` is not a milestone id (M<n> with n >= 1, no zero padding)")
                    continue
            if kind == "start":
                if name in spans or name in opened:
                    errors.append(f"line {number}: duplicate `<!-- {name}:start -->`")
                elif opened:
                    errors.append(f"line {number}: `<!-- {name}:start -->` inside the unclosed `{next(iter(opened))}` region")
                else:
                    opened[name] = index
            elif name in opened:
                spans[name] = (opened.pop(name), index)
            elif name in spans:
                errors.append(f"line {number}: duplicate `<!-- {name}:end -->`")
            else:
                errors.append(f"line {number}: `<!-- {name}:end -->` has no matching start")
        errors += [f"line {index + 1}: `<!-- {name}:start -->` is never closed" for name, index in opened.items()]
        self.errors, self.spans = errors, spans

    def require_valid(self) -> None:
        """Raise `VaultError` naming the first structural problem: marker errors, a missing milestone list, or a
        list row with the wrong number of cells."""
        problems = list(self.errors)
        if not problems and "milestones" not in self.spans:
            problems.append(f"no `{LIST_START}` ... `{LIST_END}` region")
        if not problems:
            problems = self.list_rows()[1]
        if problems:
            more = f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""
            raise VaultError(f"{ROADMAP_PATH} is malformed: {problems[0]}{more}")

    def list_rows(self) -> tuple[list[dict[str, Any]], list[str]]:
        rows: list[dict[str, Any]] = []
        errors: list[str] = []
        if "milestones" not in self.spans:
            return rows, errors
        lo, hi = self.spans["milestones"]
        for index in range(lo + 1, hi):
            stripped = self.lines[index].strip()
            if not stripped.startswith("|"):
                continue
            cells = _split_row(stripped)
            if cells[0].lower() == "id" or all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                continue
            if len(cells) != LIST_COLUMNS:
                errors.append(f"line {index + 1}: milestone row has {len(cells)} cells, expected {LIST_COLUMNS} "
                              "(id | title | mtype | status | depends_on | scope | WPs)")
                continue
            rows.append({"id": cells[0], "title": cells[1], "mtype": cells[2], "status": cells[3],
                         "depends_on": _split_cell_list(cells[4]), "scope": cells[5], "wps_raw": cells[6],
                         "line_index": index})
        return rows, errors

    def milestones(self) -> list[dict[str, Any]]:
        """List rows plus, for dissected milestones, their parsed WP rows. A milestone is dissected exactly when its
        `<!-- M<n>:start -->` block exists."""
        result: list[dict[str, Any]] = []
        for row in self.list_rows()[0]:
            milestone = dict(row)
            milestone["dissected"] = row["id"] in self.spans
            milestone["rows"], milestone["parse_errors"] = [], []
            if milestone["dissected"]:
                milestone["rows"], milestone["parse_errors"] = _parse_wp_table(self.lines, self.section(row["id"], "### WPs"))
            result.append(milestone)
        return result

    def block_range(self, mid: str) -> tuple[int, int] | None:
        span = self.spans.get(mid)
        return None if span is None else (span[0] + 1, span[1])

    def section(self, mid: str, heading: str) -> tuple[int, int] | None:
        bounds = self.block_range(mid)
        return None if bounds is None else _section_bounds(self.lines, heading, *bounds)

    def replace_section_body(self, mid: str, heading: str, body: list[str]) -> None:
        found = self.section(mid, heading)
        if found is not None:
            self.lines[found[0] + 1:found[1]] = body
        else:
            lo, hi = self.block_range(mid)  # type: ignore[misc]
            log = _section_bounds(self.lines, "### Log", lo, hi)
            at = log[0] if log else hi
            self.lines[at:at] = [heading, *body]
        self._scan()

    def append_to_section(self, mid: str, heading: str, line: str) -> None:
        found = self.section(mid, heading)
        if found is None:
            at = self.block_range(mid)[1]  # type: ignore[index]
            self.lines[at:at] = [heading, line]
        else:
            end = found[1]
            while end - 1 > found[0] and not self.lines[end - 1].strip():
                end -= 1
            self.lines.insert(end, line)
        self._scan()

    def set_wp_status(self, mid: str, wp_id: str, status: str) -> str:
        """Replace the status cell of one WP row; returns the previous status. Raises when the row is absent."""
        found = self.section(mid, "### WPs")
        if found is not None:
            for index in range(found[0] + 1, found[1]):
                stripped = self.lines[index].strip()
                if not stripped.startswith("|"):
                    continue
                cells = _split_row(stripped)
                if len(cells) == WP_COLUMNS and cells[0] == wp_id:
                    previous = cells[-1]
                    cells[-1] = status
                    self.lines[index] = "| " + " | ".join(cells) + " |"
                    return previous
        raise VaultError(f"WP {wp_id} not found in the `### WPs` table of {mid}")

    def update_row(self, mid: str, **changes: Any) -> None:
        matches = [row for row in self.list_rows()[0] if row["id"] == mid]
        if len(matches) != 1:
            raise VaultError(f"milestone {mid} must appear exactly once in the milestones table")
        row = {**matches[0], **changes}
        self.lines[row["line_index"]] = _render_row(row)

    def add_row(self, row: dict[str, Any]) -> None:
        lo, hi = self.spans["milestones"]
        pipes = [i for i in range(lo + 1, hi) if self.lines[i].strip().startswith("|")]
        at = pipes[-1] + 1 if pipes else hi
        self.lines.insert(at, _render_row(row))
        self._scan()

    def append_block(self, block: list[str]) -> None:
        """Append a milestone block at the bottom of the file; existing blocks are never reordered."""
        self.lines += ["", *block]
        self._scan()

    def refresh(self, graph_for: list[str] | tuple[str, ...] = ()) -> None:
        """Regenerate the derived parts: the `### Graph` body of each milestone in `graph_for`, every WPs cell, and
        the matrix. Deterministic, so a second call changes nothing."""
        for mid in graph_for:
            if mid in self.spans:
                rows, _ = _parse_wp_table(self.lines, self.section(mid, "### WPs"))
                self.replace_section_body(mid, "### Graph", _render_graph_block(rows))
        milestones = self.milestones()
        for m in milestones:
            done = sum(1 for r in m["rows"] if r["status"] == "done")
            self.lines[m["line_index"]] = _render_row(m, f"{done}/{len(m['rows'])}")
        matrix = _render_matrix(milestones)
        if "matrix" in self.spans:
            first, last = self.spans["matrix"]
            self.lines[first:last + 1] = matrix
        else:
            at = self.spans["milestones"][1] + 1
            self.lines[at:at] = ["", *matrix]
        self._scan()

    def refreshed_text(self, graph_for: list[str] | tuple[str, ...] = ()) -> str:
        self.require_valid()
        self.refresh(graph_for)
        return self.render()

    def render(self) -> str:
        return _join_lines(self.lines)

    def changed(self) -> bool:
        return self.render() != self.original


def _load_roadmap(vault: Path) -> _Roadmap:
    """Read and structurally validate ROADMAP.md; raises `VaultError` when it is missing, linked, or malformed."""
    path = vault / ROADMAP_PATH
    if _is_link(path) or not path.is_file():
        raise VaultError(f"{ROADMAP_PATH} is missing from the vault; restore it from the vault's git history")
    text = path.read_text(encoding="utf-8", errors="replace")
    version = _schema_version(vault)
    if LIST_START not in text and version < VAULT_SCHEMA_VERSION:
        raise VaultError(f"vault is at schema {version}, so {ROADMAP_PATH} has no milestone list yet; `ensure` upgrades "
                         "it once the vault has no uncommitted edits")
    roadmap = _Roadmap(text)
    roadmap.require_valid()
    return roadmap


def _save_roadmap(vault: Path, roadmap: _Roadmap) -> bool:
    """Write ROADMAP.md when it changed; True when it did."""
    if not roadmap.changed():
        return False
    _write_text(vault / ROADMAP_PATH, roadmap.render())
    return True


# --------------------------------------------------------------------------------------
# milestone and work-package validation
# --------------------------------------------------------------------------------------

def _find_milestone(milestones: list[dict[str, Any]], mid: str) -> dict[str, Any]:
    if not M_ID.fullmatch(mid):
        raise VaultError(f"{mid!r} is not a milestone id (expected M<n> with n >= 1, e.g. M3)")
    found = [m for m in milestones if m["id"] == mid]
    if not found:
        raise VaultError(f"milestone {mid} not found in {ROADMAP_PATH}")
    if len(found) > 1:
        raise VaultError(f"milestone id {mid} appears {len(found)} times in {ROADMAP_PATH}")
    return found[0]


def _row_problems(m: dict[str, Any], milestones: list[dict[str, Any]]) -> list[str]:
    """Problems of one milestone's list row: id, type/series, status, title, and dependencies."""
    mid = m["id"]
    errors: list[str] = []
    ids = {x["id"] for x in milestones}
    if not M_ID.fullmatch(mid):
        errors.append(f"{mid!r} (line {m['line_index'] + 1}): id must match M<n> with n >= 1 and no zero padding (e.g. M3)")
    else:
        if sum(1 for x in milestones if x["id"] == mid) > 1:
            errors.append(f"{mid}: id appears more than once in the milestones table")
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
    if not m["title"] or len(m["title"]) > M_TITLE_MAX:
        errors.append(f"{mid}: title must be 1-{M_TITLE_MAX} characters (got {len(m['title'])})")
    for dep in m["depends_on"]:
        if not M_ID.fullmatch(dep):
            errors.append(f"{mid}: depends_on entry {dep!r} is not a milestone id (expected M<n>, or '-' for none)")
        elif dep == mid:
            errors.append(f"{mid}: depends_on lists itself")
        elif dep not in ids:
            errors.append(f"{mid}: depends_on unknown milestone {dep}")
    for group in _find_cycles({x["id"]: x["depends_on"] for x in milestones}):
        if mid in group:
            errors.append(f"{mid}: milestone dependency cycle: " + " -> ".join(group + group[:1]))
    return errors


def _list_problems(roadmap: _Roadmap, milestones: list[dict[str, Any]]) -> list[str]:
    """Every list-level problem (row rules, duplicate ids, cycles, blocks without a row), deduplicated."""
    problems: list[str] = []
    for m in milestones:
        problems += _row_problems(m, milestones)
    ids = {m["id"] for m in milestones}
    problems += [f"{name}: block `<!-- {name}:start -->` has no row in the milestones table"
                 for name in sorted(roadmap.spans, key=_m_num) if name not in {"milestones", "matrix"} and name not in ids]
    return list(dict.fromkeys(problems))


def _require_clean_list(roadmap: _Roadmap, milestones: list[dict[str, Any]], action: str) -> None:
    problems = _list_problems(roadmap, milestones)
    if problems:
        more = f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""
        raise VaultError(f"cannot {action} while {ROADMAP_PATH} has problems: {problems[0]}{more}; fix them and run `roadmap`")


def _validate_milestone(m: dict[str, Any], milestones: list[dict[str, Any]]) -> list[str]:
    """Specific, actionable problems of one milestone and its WP table; an empty list means valid."""
    mid = m["id"]
    errors = _row_problems(m, milestones)
    if not m["dissected"]:
        return errors + [f"{mid}: not dissected yet (run `dissect {mid}`, then fill its `### WPs` table)"]
    errors += [f"{mid}: {problem}" for problem in m["parse_errors"]]
    errors += _validate_wps(m)
    return errors

def _validate_wps(m: dict[str, Any]) -> list[str]:
    mid = m["id"]
    rows = m["rows"]
    errors: list[str] = []
    if not rows and not m["parse_errors"]:
        return [f"{mid}: the `### WPs` table has no rows"]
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

# --------------------------------------------------------------------------------------
# milestone commands
# --------------------------------------------------------------------------------------

def next_milestone(milestones: list[dict[str, Any]]) -> dict[str, str] | None:
    """The in-progress milestone to resume, else the lowest-numbered planned one whose dependencies are all done."""
    status_of = {m["id"]: m["status"] for m in milestones}
    candidates = [m for m in milestones if m["status"] in {"planned", "in-progress"}
                  and all(status_of.get(d) == "done" for d in m["depends_on"])]
    if not candidates:
        return None
    best = min(candidates, key=lambda m: (m["status"] != "in-progress", _m_num(m["id"]), m["line_index"]))
    return {"id": best["id"], "status": best["status"], "title": best["title"]}


def _next_milestone_id(milestones: list[dict[str, Any]], series: str) -> str:
    numbers = [int(m["id"][1:]) for m in milestones if M_ID.fullmatch(m["id"])]
    if series == "fix":
        return f"M{max([n for n in numbers if n >= M_FIX_BASE], default=M_FIX_BASE - 1) + 1}"
    following = max([n for n in numbers if n < M_FIX_BASE], default=0) + 1
    if following >= M_FIX_BASE:
        raise VaultError(f"the normal milestone series is exhausted (M{M_FIX_BASE - 1} is the last id)")
    return f"M{following}"


def create_milestone(project: Path, title: str, series: str, mtype: str, depends_on: list[str]) -> dict[str, Any]:
    """Add a `planned` row to the milestones table with the next id of `series` (normal M1.. or fix M1000..). The
    scope cell starts as `-`; the keeper fills it in the table. `title` is cut to 120 characters, `|` becomes `/`."""
    if series not in {"normal", "fix"}:
        raise VaultError("--series must be normal or fix")
    mtype = mtype or ("build" if series == "normal" else "fix")
    allowed = ("build", "audit") if series == "normal" else ("perf", "fix")
    if mtype not in allowed:
        raise VaultError(f"--series {series} accepts --mtype {' or '.join(allowed)} (got {mtype})")
    clean_title = _cell(title, M_TITLE_MAX)
    if not clean_title:
        raise VaultError("title (-m) must not be empty")
    dependency_ids = list(dict.fromkeys(depends_on))
    created: dict[str, str] = {}

    def mutate(vault: Path) -> None:
        roadmap = _load_roadmap(vault)
        milestones = roadmap.milestones()
        _require_clean_list(roadmap, milestones, "add a milestone")
        known = {m["id"] for m in milestones}
        for dep in dependency_ids:
            if not M_ID.fullmatch(dep) or dep not in known:
                raise VaultError(f"--depends-on {dep!r} is not an existing milestone id (M<n>)")
        mid = _next_milestone_id(milestones, series)
        roadmap.add_row({"id": mid, "title": clean_title, "mtype": mtype, "status": "planned",
                         "depends_on": dependency_ids, "scope": "-"})
        roadmap.refresh()
        _save_roadmap(vault, roadmap)
        _append_event(vault, mid, "created", "claude", "", "planned", clean_title)
        created["id"] = mid

    commit_ref = _write_under_lock(project, lambda: f"claude(new-m): {created['id']} {clean_title}", mutate)
    return {"id": created["id"], "path": ROADMAP_PATH, "commit": commit_ref}


def dissect_milestone(project: Path, mid: str) -> dict[str, Any]:
    """Append the empty `<!-- M<n>:start -->` block (WP table header, empty graph, one log line) to the bottom of
    ROADMAP.md. Errors when the block already exists. The keeper then fills the WP rows with Edit."""
    now = time.strftime("%Y-%m-%dT%H:%M")

    def mutate(vault: Path) -> None:
        roadmap = _load_roadmap(vault)
        milestones = roadmap.milestones()
        _require_clean_list(roadmap, milestones, f"dissect {mid}")
        milestone = _find_milestone(milestones, mid)
        if milestone["dissected"]:
            raise VaultError(f"{mid} is already dissected: its `<!-- {mid}:start -->` block exists")
        roadmap.append_block(_block_lines(mid, milestone["title"], list(WP_TABLE_HEADER), _render_graph_block([]),
                                          [f"- {now} dissected"]))
        roadmap.refresh()
        _save_roadmap(vault, roadmap)

    commit_ref = _write_under_lock(project, f"claude(dissect): {mid}", mutate)
    return {"id": mid, "path": ROADMAP_PATH, "commit": commit_ref}


def set_milestone_status(project: Path, mid: str, status: str) -> dict[str, Any]:
    """Move a milestone between planned, in-progress, and blocked. `done` and `dropped` are set only by `finish`
    (which checks the WPs), and a closed milestone is not reopened."""
    if status not in M_SETTABLE_STATUSES:
        raise VaultError("m-set --status must be one of: " + ", ".join(M_SETTABLE_STATUSES)
                         + " (done and dropped only via `finish`)")
    now = time.strftime("%Y-%m-%dT%H:%M")
    outcome: dict[str, str] = {}

    def mutate(vault: Path) -> None:
        roadmap = _load_roadmap(vault)
        milestones = roadmap.milestones()
        _require_clean_list(roadmap, milestones, f"change the status of {mid}")
        milestone = _find_milestone(milestones, mid)
        previous = milestone["status"]
        if previous in DONE_STATUSES:
            raise VaultError(f"{mid} is already {previous}")
        outcome["from"] = previous
        if previous != status:
            roadmap.update_row(mid, status=status)
            if milestone["dissected"]:
                roadmap.append_to_section(mid, "### Log", f"- {now} {status}")
        roadmap.refresh()
        _save_roadmap(vault, roadmap)

    commit_ref = _write_under_lock(project, f"claude(m-set): {mid} {status}", mutate)
    return {"id": mid, "from": outcome["from"], "to": status, "commit": commit_ref}


def wp_check(project: Path, mid: str, write: bool) -> dict[str, Any]:
    """Validate one milestone; with `write` and no errors, regenerate its `### Graph` block and the derived list
    and matrix cells (no-op when identical)."""
    project = Path(project).resolve()
    vault = vault_path(project)
    milestones = _load_roadmap(vault).milestones()
    milestone = _find_milestone(milestones, mid)
    errors = _validate_milestone(milestone, milestones)
    result: dict[str, Any] = {"id": mid, "ok": not errors, "errors": errors, "wps": len(milestone["rows"])}
    if write and not errors:
        outcome: list[str] = []

        def mutate(locked_vault: Path) -> None:
            roadmap = _load_roadmap(locked_vault)
            roadmap.refresh(graph_for=[mid])
            outcome.append("written" if _save_roadmap(locked_vault, roadmap) else "unchanged")

        commit_ref = _write_under_lock(project, f"claude(wp-check): {mid} graph", mutate)
        result["graph"] = outcome[0]
        result["commit"] = commit_ref
    return result


def wp_ready(project: Path, mid: str) -> tuple[list[dict[str, Any]], str]:
    """Startable WPs of a valid milestone: status todo, every dependency done, and a write scope disjoint from every
    running WP and every earlier startable WP. An empty scope is unknown and therefore runs alone."""
    milestones = _load_roadmap(vault_path(Path(project).resolve())).milestones()
    milestone = _find_milestone(milestones, mid)
    errors = _validate_milestone(milestone, milestones)
    if errors:
        raise VaultError(f"{mid} has {len(errors)} validation error(s); run `wp-check {mid}`. First: {errors[0]}")
    if milestone["status"] in DONE_STATUSES:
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


def wp_set(project: Path, targets: list[str], status: str) -> dict[str, Any]:
    """Set the status of one or more `M<n>.WP<k>` work packages. A planned milestone becomes in-progress when one of
    its WPs starts running or completes. All targets are validated before the file is written."""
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
        roadmap = _load_roadmap(vault)
        milestones = roadmap.milestones()
        local: list[dict[str, str]] = []
        for mid, wps in grouped.items():
            milestone = _find_milestone(milestones, mid)
            if not milestone["dissected"]:
                raise VaultError(f"{mid} is not dissected yet; run `dissect {mid}` and fill its `### WPs` table first")
            if milestone["parse_errors"]:
                raise VaultError(f"{mid}: {milestone['parse_errors'][0]}")
            for wp in wps:
                previous = roadmap.set_wp_status(mid, wp, status)
                local.append({"id": f"{mid}.{wp}", "from": previous, "to": status})
                roadmap.append_to_section(mid, "### Log", f"- {now} {wp} {status}")
            if status in {"running", "done"} and milestone["status"] == "planned":
                roadmap.update_row(mid, status="in-progress")
        roadmap.refresh(graph_for=list(grouped))
        _save_roadmap(vault, roadmap)
        for change in local:
            _append_event(vault, change["id"], "wp-status", "claude", change["from"], change["to"],
                          f"{change['id']} {change['from']} -> {change['to']}")
        changes.extend(local)

    commit_ref = _write_under_lock(project, f"claude(wp-set): {','.join(targets)} {status}"[:300], mutate)
    return {"changed": changes, "commit": commit_ref}


def roadmap_report(project: Path, write: bool) -> dict[str, Any]:
    """Milestone summary; `write` also refreshes the WPs column and the dependency matrix of ROADMAP.md."""
    project = Path(project).resolve()
    vault = vault_path(project)
    roadmap = _load_roadmap(vault)
    milestones = roadmap.milestones()
    report: dict[str, Any] = {
        "milestones": [{"id": m["id"], "status": m["status"], "mtype": m["mtype"],
                        "wps": f"{sum(1 for r in m['rows'] if r['status'] == 'done')}/{len(m['rows'])}"}
                       for m in sorted(milestones, key=lambda m: (_m_num(m["id"]), m["line_index"]))],
        "next": next_milestone(milestones),
        "problems": _list_problems(roadmap, milestones)[:PROBLEM_CAP],
    }
    if write:
        outcome: dict[str, bool] = {}

        def mutate(locked_vault: Path) -> None:
            fresh = _load_roadmap(locked_vault)
            fresh.refresh()
            outcome["changed"] = _save_roadmap(locked_vault, fresh)

        report["commit"] = _write_under_lock(project, "claude(roadmap): refresh roadmap", mutate)
        report["roadmap"] = ROADMAP_PATH
        report["written"] = outcome["changed"]
    return report


def finish_milestone(project: Path, mid: str, status: str) -> dict[str, Any]:
    """Close a milestone as `done` (valid table, every WP done or dropped, and the final review WP done) or
    `dropped`, then refresh the derived roadmap cells."""
    if status not in {"done", "dropped"}:
        raise VaultError("finish --status must be done or dropped")
    now = time.strftime("%Y-%m-%dT%H:%M")

    def mutate(vault: Path) -> None:
        roadmap = _load_roadmap(vault)
        milestones = roadmap.milestones()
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
        roadmap.update_row(mid, status=status)
        if milestone["dissected"]:
            roadmap.append_to_section(mid, "### Log", f"- {now} {status}")
        roadmap.refresh()
        _save_roadmap(vault, roadmap)
        _append_event(vault, mid, "completed" if status == "done" else "dropped", "claude", previous, status,
                      f"{mid} {status}")

    commit_ref = _write_under_lock(project, f"claude(finish): {mid} {status}", mutate)
    return {"id": mid, "status": status, "commit": commit_ref}


def open_items(project: Path, current: dict[str, Any] | None = None) -> dict[str, Any]:
    """What needs attention: dirty files, unprocessed inbox bullets, in-progress or blocked milestones, and the
    next milestone to start. A damaged roadmap is reported as `roadmap_error` instead of raising, so hooks keep
    working."""
    project = Path(project).resolve()
    vault = vault_path(project)
    current = current if current is not None else status(project)
    summary: dict[str, Any] = {"dirty": current["dirty"], "inbox_unprocessed": _inbox_unprocessed(vault),
                               "active": [], "next_milestone": None}
    try:
        milestones = _load_roadmap(vault).milestones()
    except VaultError as exc:
        summary["roadmap_error"] = str(exc)
        return summary
    summary["active"] = [{"id": m["id"], "status": m["status"], "title": m["title"]}
                         for m in sorted(milestones, key=lambda m: (_m_num(m["id"]), m["line_index"]))
                         if m["status"] in {"in-progress", "blocked"}]
    summary["next_milestone"] = next_milestone(milestones)
    return summary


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
        summary = open_items(project, current)
    except (VaultError, GitMissing, OSError) as exc:
        return f"VAULT: unavailable ({exc})"
    active = summary["active"]
    header = f"VAULT: {state} | dirty={current['count']} | active={len(active)} | inbox={summary['inbox_unprocessed']}"
    lines = [header]
    if info.get("migration"):
        lines.append(f"MIGRATION: {info['migration']}")
    if current["count"]:
        lines.append("DIRTY: " + ", ".join(current["dirty"][:8]) + (" ..." if current["count"] > 8 else ""))
    if summary.get("roadmap_error") and not info.get("migration"):
        lines.append(f"ROADMAP-ERROR: {summary['roadmap_error']}")
    for item in active[:OPEN_LINE_CAP]:
        lines.append(f"M-ACTIVE: {item['id']} {item['status']} {item['title']}")
    if len(active) > OPEN_LINE_CAP:
        lines.append(f"M-ACTIVE: ... +{len(active) - OPEN_LINE_CAP} more")
    upcoming = summary["next_milestone"]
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
    new_p = add("new-m")
    new_p.add_argument("-m", "--title", required=True, help="milestone title (max 120 characters)")
    new_p.add_argument("--mtype", default=None, choices=list(M_TYPES), help="default build (fix for --series fix)")
    new_p.add_argument("--series", default="normal", choices=["normal", "fix"],
                       help="id series: normal (M1..) or fix (M1000..)")
    new_p.add_argument("--depends-on", type=_csv, default=[], help="comma-separated milestone ids such as M1,M2")
    dissect_p = add("dissect")
    dissect_p.add_argument("milestone", help="milestone id such as M3")
    mset_p = add("m-set")
    mset_p.add_argument("milestone", help="milestone id such as M3")
    mset_p.add_argument("--status", required=True, choices=list(M_SETTABLE_STATUSES))
    check_p = add("wp-check")
    check_p.add_argument("milestone", help="milestone id such as M3")
    check_p.add_argument("--write", action="store_true", help="write the generated ### Graph block when valid")
    ready_p = add("wp-ready")
    ready_p.add_argument("milestone", help="milestone id such as M3")
    set_p = add("wp-set")
    set_p.add_argument("targets", type=_csv, help="comma-separated work package ids such as M3.WP1,M3.WP2")
    set_p.add_argument("--status", required=True, choices=list(WP_STATUSES))
    roadmap_p = add("roadmap")
    roadmap_p.add_argument("--write", action="store_true", help="refresh the WPs column and matrix of ROADMAP.md")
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
        elif args.command == "new-m":
            print(json.dumps(create_milestone(project, args.title, args.series, args.mtype or "", args.depends_on)))
        elif args.command == "dissect":
            print(json.dumps(dissect_milestone(project, args.milestone)))
        elif args.command == "m-set":
            print(json.dumps(set_milestone_status(project, args.milestone, args.status)))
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
        return 0
    except (VaultError, GitMissing, OSError) as exc:
        print(f"vault_ctl {args.command} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
