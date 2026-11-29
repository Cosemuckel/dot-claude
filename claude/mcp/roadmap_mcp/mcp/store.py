"""SQLite store primitives for the roadmap MCP: connections, transactions, and error mapping.

Standard library only. This module owns the store path, the storage error type, and the migration
runner (schema.sql is step 1), and the CRUD primitives (WP3). It holds no roadmap rules: cycle checks,
gates, and status transitions belong to the engine (M3).

Requires Python 3.11+: error classification reads sqlite3.Error.sqlite_errorcode.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

Operation = Literal["read", "write", "migration"]

# Per README: the store is mcp/roadmap.db, beside this module.
# ROADMAP_MCP_DB overrides the default, which sits beside this module so the store follows the package when it moves.
STORE_PATH = Path(os.environ.get("ROADMAP_MCP_DB") or Path(__file__).resolve().parent / "roadmap.db")

# Busy timeout in milliseconds. A writer that cannot take the lock within this window gets database_busy.
BUSY_TIMEOUT_MS = 5000

# SQLite primary result codes. The extended codes (for example SQLITE_BUSY_TIMEOUT) share these low bits.
_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6
_PRIMARY_CODE_MASK = 0xFF


class StoreError(Exception):
    """A storage failure with a JSON error code from docs/roadmap-mcp-errors-caveats.md, section 3.

    The server maps these attributes directly onto the error envelope. The original sqlite3 exception,
    when there is one, is attached as __cause__ and is never swallowed.
    """

    def __init__(self, code: str, message: str, *, retryable: bool, details: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details


def map_error(exc: sqlite3.Error, operation: Operation) -> StoreError:
    """Classify a sqlite3 error as database_busy or storage_error.

    SQLITE_BUSY and SQLITE_LOCKED (and their extended codes) become database_busy, which is retryable.
    Every other sqlite3 error becomes storage_error, which is not. The caller raises the result
    with `from exc` so the cause is kept. The result never includes SQL text.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (code & _PRIMARY_CODE_MASK) in (_SQLITE_BUSY, _SQLITE_LOCKED):
        return StoreError(
            "database_busy",
            f"database is locked; lock not acquired within {BUSY_TIMEOUT_MS} ms",
            retryable=True,
            details={"operation": operation, "timeout_ms": BUSY_TIMEOUT_MS},
        )
    return StoreError(
        "storage_error",
        "storage error; the transaction, if any, was rolled back",
        retryable=False,
        details={"sqlite_code": getattr(exc, "sqlite_errorname", None)},
    )


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open a roadmap database connection with WAL, busy timeout, and foreign keys enabled.

    path defaults to STORE_PATH; tests pass a temporary file. The connection uses autocommit mode
    (isolation_level=None) so that transactions are controlled only by transaction(). The parent
    directory must already exist. Raises StoreError (storage_error or database_busy) on failure, and
    closes the connection before raising.
    """
    db_path = STORE_PATH if path is None else Path(path)
    try:
        conn = sqlite3.connect(str(db_path), isolation_level=None)
    except sqlite3.Error as exc:
        raise map_error(exc, "write") from exc

    # Order matters: busy_timeout must be set before journal_mode, because switching to WAL needs a lock.
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode != "wal":
            # Non-local or unsupported storage can report another mode. WAL is required, so fail loudly.
            raise StoreError(
                "storage_error",
                f"could not enable WAL journal mode (got {mode!r})",
                retryable=False,
                details={"sqlite_code": None},
            )
    except sqlite3.Error as exc:
        conn.close()
        raise map_error(exc, "write") from exc
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection, operation: Operation = "write") -> Iterator[sqlite3.Connection]:
    """Run the enclosed block inside one BEGIN IMMEDIATE transaction.

    The write lock is taken at BEGIN, so a read-modify-write inside the block cannot lose an update.
    On normal exit the transaction is committed. If the block or the COMMIT raises, the transaction is
    rolled back and the error propagates. sqlite3 errors are mapped with map_error, tagged with
    operation (the migration runner passes "migration"); other exceptions propagate unchanged.
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise map_error(exc, operation) from exc

    try:
        yield conn
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        _rollback(conn)
        raise map_error(exc, operation) from exc
    except BaseException:
        _rollback(conn)
        raise


def _rollback(conn: sqlite3.Connection) -> None:
    # A failed COMMIT (for example SQLITE_BUSY) leaves the transaction open, so roll back explicitly.
    # A failed ROLLBACK raises instead of being hidden; the original error stays in __context__.
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise map_error(exc, "write") from exc


# Migration steps. Step N (1-based) takes the database from user_version N-1 to N. A shipped step is never
# edited; a schema change is a new step appended to _STEPS. The supported version is len(_STEPS).
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def _apply_schema_file(conn: sqlite3.Connection, path: Path) -> None:
    """Run a DDL file one statement at a time through the caller's open transaction.

    executescript() is not used because it issues a COMMIT before it runs, which would end the step's
    transaction early. sqlite3.complete_statement splits the file and ignores semicolons inside -- comments
    and string literals. The file may end with comments but not with an unterminated statement.
    """
    pending = ""
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            conn.execute(pending)
            pending = ""
    code_lines = [s for s in (l.strip() for l in pending.splitlines()) if s and not s.startswith("--")]
    if code_lines:
        raise StoreError(
            "internal_error",
            f"{path.name} ends with an unterminated statement",
            retryable=False,
            details={},
        )


def _step_1_baseline(conn: sqlite3.Connection) -> None:
    _apply_schema_file(conn, SCHEMA_PATH)


_STEPS: tuple[Callable[[sqlite3.Connection], None], ...] = (_step_1_baseline,)


def _read_user_version(conn: sqlite3.Connection, operation: Operation) -> int:
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        raise map_error(exc, operation) from exc


def _refuse_if_newer(found: int, supported: int) -> None:
    # Refusal is checked before any write, so a refused database file is never modified by migrate().
    if found > supported:
        raise StoreError(
            "migration_refused",
            f"database schema version {found} is newer than supported version {supported}",
            retryable=False,
            details={"database_version": found, "supported_version": supported},
        )


def _apply_step(conn: sqlite3.Connection, target: int) -> None:
    # The version is read again under the write lock: another connection may have applied this step
    # between migrate()'s check and BEGIN IMMEDIATE. The step and its user_version bump commit together.
    with transaction(conn, "migration") as tx:
        current = _read_user_version(tx, "migration")
        _refuse_if_newer(current, len(_STEPS))
        if current >= target:
            return
        if current != target - 1:
            raise StoreError(
                "internal_error",
                f"cannot apply migration step {target} to user_version {current}",
                retryable=False,
                details={},
            )
        _STEPS[target - 1](tx)
        tx.execute(f"PRAGMA user_version = {target}")


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the database up to the supported schema version, one transaction per step.

    A new database (user_version 0) receives every step; a database already at the supported version is
    left untouched. Raises StoreError migration_refused when user_version is newer than the code knows.
    A failing step rolls back and leaves user_version at the last applied step, and the StoreError
    (storage_error or database_busy) is raised with the sqlite3 cause attached.
    """
    found = _read_user_version(conn, "migration")
    _refuse_if_newer(found, len(_STEPS))
    for target in range(found + 1, len(_STEPS) + 1):
        _apply_step(conn, target)


# ---------------------------------------------------------------------------
# CRUD primitives (WP3).
#
# Each write primitive runs in one transaction(conn): it bumps roadmap_state.revision once, stamps the rows it
# touches with that revision, and commits or rolls back as a whole. Read primitives use the plain connection.
# Values are always bound parameters. The only SQL built at run time is the SET clause of update_*, and its
# column names are fixed in this module. Rules that need context (cycles, gates, transitions, unknown
# dependency targets) belong to the engine (M3); a violated CHECK or foreign key surfaces as storage_error.

IdSeries = Literal["milestone_short", "milestone_long"]
MilestoneType = Literal["build", "audit"]
MilestoneStatus = Literal["planned", "in-progress", "done", "blocked", "dropped"]
WpKind = Literal["build", "audit", "review"]
WpDepth = Literal["surface", "full"]
WpStatus = Literal["todo", "done", "blocked", "dropped"]
CaveatKind = Literal["blocker", "risk", "note"]
CaveatState = Literal["open", "resolved"]


@dataclass(frozen=True)
class Milestone:
    id: str
    seq: int
    id_series: IdSeries
    title: str
    mtype: MilestoneType
    status: MilestoneStatus
    description: str
    next_wp_seq: int
    updated_revision: int


@dataclass(frozen=True)
class Wp:
    id: str
    milestone_id: str
    seq: int
    title: str
    kind: WpKind
    depth: WpDepth
    scope: str
    calls: int | None
    status: WpStatus
    updated_revision: int


@dataclass(frozen=True)
class Caveat:
    id: int
    milestone_id: str | None
    wp_id: str | None
    kind: CaveatKind
    text: str
    state: CaveatState
    created_revision: int
    resolved_revision: int | None


_MILESTONE_COLUMNS = "id, seq, id_series, title, mtype, status, description, next_wp_seq, updated_revision"
_WP_COLUMNS = "id, milestone_id, seq, title, kind, depth, scope, calls, status, updated_revision"
_CAVEAT_COLUMNS = "id, milestone_id, wp_id, kind, text, state, created_revision, resolved_revision"


def _fetch(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = (), operation: Operation = "read"
) -> list[tuple[Any, ...]]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise map_error(exc, operation) from exc


def _unknown_id(entity: str, id_: str | int, role: str = "target") -> StoreError:
    return StoreError(
        "unknown_id",
        f"{entity} {id_!r} does not exist",
        retryable=False,
        details={"entity": entity, "id": id_, "role": role},
    )


def _assignments(fields: dict[str, Any]) -> tuple[str, list[Any]]:
    # Keys are fixed column names from the calling update_* function; values stay bound parameters.
    supplied = {column: value for column, value in fields.items() if value is not None}
    if not supplied:
        raise ValueError("an update needs at least one field")
    clause = ", ".join(f"{column} = ?" for column in supplied)
    return clause, list(supplied.values())


def _bump_revision(tx: sqlite3.Connection) -> int:
    tx.execute("UPDATE roadmap_state SET revision = revision + 1 WHERE id = 1")
    return int(_fetch(tx, "SELECT revision FROM roadmap_state WHERE id = 1", operation="write")[0][0])


class Writes:
    """An open transaction's connection, plus the one revision every write in that transaction shares.

    The revision is bumped on the first write and reused by the rest, so a tool call that writes several rows
    advances roadmap_state.revision once, and a call that writes nothing leaves it unchanged. The *_in_tx
    primitives take a Writes; the public primitives open their own transaction around the same code.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._revision: int | None = None

    def revision(self) -> int:
        if self._revision is None:
            self._revision = _bump_revision(self.conn)
        return self._revision


def _allocate_milestone_seq(tx: sqlite3.Connection, series: IdSeries) -> int:
    rows = _fetch(
        tx, "SELECT next_value, max_value FROM id_counter WHERE series = ?", (series,), operation="write"
    )
    if not rows:
        raise StoreError(
            "storage_error",
            f"id series {series!r} is missing",
            retryable=False,
            details={"series": series, "sqlite_code": None},
        )
    next_value, max_value = rows[0]
    if max_value is not None and next_value > max_value:
        # The error catalogue has no exhaustion code; this is reported as storage_error with a reason.
        raise StoreError(
            "storage_error",
            f"id series {series!r} is exhausted",
            retryable=False,
            details={
                "series": series,
                "reason": "id_series_exhausted",
                "max_value": max_value,
                "sqlite_code": None,
            },
        )
    tx.execute("UPDATE id_counter SET next_value = next_value + 1 WHERE series = ?", (series,))
    return int(next_value)


def get_revision(conn: sqlite3.Connection) -> int:
    """Return the current roadmap revision (roadmap_state.revision)."""
    return int(_fetch(conn, "SELECT revision FROM roadmap_state WHERE id = 1")[0][0])


def get_milestone(conn: sqlite3.Connection, milestone_id: str) -> Milestone | None:
    rows = _fetch(conn, f"SELECT {_MILESTONE_COLUMNS} FROM milestone WHERE id = ?", (milestone_id,))
    return Milestone(*rows[0]) if rows else None


def list_milestones(conn: sqlite3.Connection) -> list[Milestone]:
    rows = _fetch(conn, f"SELECT {_MILESTONE_COLUMNS} FROM milestone ORDER BY seq")
    return [Milestone(*row) for row in rows]


def insert_milestone(
    conn: sqlite3.Connection,
    *,
    series: IdSeries,
    title: str,
    mtype: MilestoneType,
    status: MilestoneStatus = "planned",
    description: str = "",
) -> Milestone:
    """Allocate the next ID in the series and insert the milestone in one transaction."""
    with transaction(conn) as tx:
        return insert_milestone_in_tx(
            Writes(tx), series=series, title=title, mtype=mtype, status=status, description=description
        )


def insert_milestone_in_tx(
    writes: Writes,
    *,
    series: IdSeries,
    title: str,
    mtype: MilestoneType,
    status: MilestoneStatus = "planned",
    description: str = "",
) -> Milestone:
    """insert_milestone inside the caller's open transaction."""
    tx = writes.conn
    revision = writes.revision()
    seq = _allocate_milestone_seq(tx, series)
    milestone_id = f"M{seq}"
    tx.execute(
        "INSERT INTO milestone (id, seq, id_series, title, mtype, status, description, next_wp_seq,"
        " updated_revision) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (milestone_id, seq, series, title, mtype, status, description, revision),
    )
    return Milestone(
        *_fetch(tx, f"SELECT {_MILESTONE_COLUMNS} FROM milestone WHERE id = ?", (milestone_id,), "write")[0]
    )


def update_milestone(
    conn: sqlite3.Connection,
    milestone_id: str,
    *,
    title: str | None = None,
    status: MilestoneStatus | None = None,
    description: str | None = None,
) -> Milestone:
    """Set the supplied mutable fields (None means unchanged). Transition rules are checked by the engine."""
    with transaction(conn) as tx:
        return update_milestone_in_tx(Writes(tx), milestone_id, title=title, status=status, description=description)


def update_milestone_in_tx(
    writes: Writes,
    milestone_id: str,
    *,
    title: str | None = None,
    status: MilestoneStatus | None = None,
    description: str | None = None,
) -> Milestone:
    """update_milestone inside the caller's open transaction."""
    clause, values = _assignments({"title": title, "status": status, "description": description})
    tx = writes.conn
    revision = writes.revision()
    updated = tx.execute(
        f"UPDATE milestone SET {clause}, updated_revision = ? WHERE id = ?", (*values, revision, milestone_id)
    )
    if updated.rowcount == 0:
        raise _unknown_id("milestone", milestone_id)
    return Milestone(
        *_fetch(tx, f"SELECT {_MILESTONE_COLUMNS} FROM milestone WHERE id = ?", (milestone_id,), "write")[0]
    )


def get_wp(conn: sqlite3.Connection, wp_id: str) -> Wp | None:
    rows = _fetch(conn, f"SELECT {_WP_COLUMNS} FROM wp WHERE id = ?", (wp_id,))
    return Wp(*rows[0]) if rows else None


def list_wps(conn: sqlite3.Connection, milestone_id: str) -> list[Wp]:
    rows = _fetch(conn, f"SELECT {_WP_COLUMNS} FROM wp WHERE milestone_id = ? ORDER BY seq", (milestone_id,))
    return [Wp(*row) for row in rows]


def insert_wp(
    conn: sqlite3.Connection,
    milestone_id: str,
    *,
    title: str,
    kind: WpKind,
    depth: WpDepth,
    scope: str = "",
    calls: int | None = None,
    status: WpStatus = "todo",
) -> Wp:
    """Take the next WP seq from the milestone counter and insert the WP in one transaction."""
    with transaction(conn) as tx:
        return insert_wp_in_tx(
            Writes(tx), milestone_id, title=title, kind=kind, depth=depth, scope=scope, calls=calls, status=status
        )


def insert_wp_in_tx(
    writes: Writes,
    milestone_id: str,
    *,
    title: str,
    kind: WpKind,
    depth: WpDepth,
    scope: str = "",
    calls: int | None = None,
    status: WpStatus = "todo",
) -> Wp:
    """insert_wp inside the caller's open transaction."""
    tx = writes.conn
    revision = writes.revision()
    counter = _fetch(tx, "SELECT next_wp_seq FROM milestone WHERE id = ?", (milestone_id,), "write")
    if not counter:
        raise _unknown_id("milestone", milestone_id)
    seq = int(counter[0][0])
    wp_id = f"{milestone_id}.WP{seq}"
    tx.execute(
        "UPDATE milestone SET next_wp_seq = next_wp_seq + 1, updated_revision = ? WHERE id = ?",
        (revision, milestone_id),
    )
    tx.execute(
        "INSERT INTO wp (id, milestone_id, seq, title, kind, depth, scope, calls, status, updated_revision)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (wp_id, milestone_id, seq, title, kind, depth, scope, calls, status, revision),
    )
    return Wp(*_fetch(tx, f"SELECT {_WP_COLUMNS} FROM wp WHERE id = ?", (wp_id,), "write")[0])


def update_wp(
    conn: sqlite3.Connection,
    wp_id: str,
    *,
    title: str | None = None,
    status: WpStatus | None = None,
    scope: str | None = None,
) -> Wp:
    """Set the supplied mutable fields (None means unchanged). Transition rules are checked by the engine."""
    with transaction(conn) as tx:
        return update_wp_in_tx(Writes(tx), wp_id, title=title, status=status, scope=scope)


def update_wp_in_tx(
    writes: Writes,
    wp_id: str,
    *,
    title: str | None = None,
    status: WpStatus | None = None,
    scope: str | None = None,
) -> Wp:
    """update_wp inside the caller's open transaction."""
    clause, values = _assignments({"title": title, "status": status, "scope": scope})
    tx = writes.conn
    revision = writes.revision()
    updated = tx.execute(f"UPDATE wp SET {clause}, updated_revision = ? WHERE id = ?", (*values, revision, wp_id))
    if updated.rowcount == 0:
        raise _unknown_id("wp", wp_id)
    return Wp(*_fetch(tx, f"SELECT {_WP_COLUMNS} FROM wp WHERE id = ?", (wp_id,), "write")[0])


def list_milestone_dependencies(conn: sqlite3.Connection, milestone_id: str) -> list[str]:
    """Return the IDs this milestone depends on, ordered by the target's seq."""
    rows = _fetch(
        conn,
        "SELECT d.depends_on_id FROM milestone_dependency d JOIN milestone m ON m.id = d.depends_on_id"
        " WHERE d.milestone_id = ? ORDER BY m.seq",
        (milestone_id,),
    )
    return [row[0] for row in rows]


def add_milestone_dependency(conn: sqlite3.Connection, milestone_id: str, depends_on_id: str) -> None:
    """Add an edge. A duplicate or a missing endpoint raises storage_error (constraint violation)."""
    with transaction(conn) as tx:
        add_milestone_dependency_in_tx(Writes(tx), milestone_id, depends_on_id)


def add_milestone_dependency_in_tx(writes: Writes, milestone_id: str, depends_on_id: str) -> None:
    """add_milestone_dependency inside the caller's open transaction."""
    tx = writes.conn
    tx.execute(
        "INSERT INTO milestone_dependency (milestone_id, depends_on_id) VALUES (?, ?)",
        (milestone_id, depends_on_id),
    )
    revision = writes.revision()
    tx.execute("UPDATE milestone SET updated_revision = ? WHERE id = ?", (revision, milestone_id))


def remove_milestone_dependency(conn: sqlite3.Connection, milestone_id: str, depends_on_id: str) -> bool:
    """Remove an edge. Returns False, and writes nothing, when the edge does not exist."""
    with transaction(conn) as tx:
        return remove_milestone_dependency_in_tx(Writes(tx), milestone_id, depends_on_id)


def remove_milestone_dependency_in_tx(writes: Writes, milestone_id: str, depends_on_id: str) -> bool:
    """remove_milestone_dependency inside the caller's open transaction."""
    tx = writes.conn
    removed = tx.execute(
        "DELETE FROM milestone_dependency WHERE milestone_id = ? AND depends_on_id = ?",
        (milestone_id, depends_on_id),
    )
    if removed.rowcount == 0:
        return False
    revision = writes.revision()
    tx.execute("UPDATE milestone SET updated_revision = ? WHERE id = ?", (revision, milestone_id))
    return True


def list_wp_dependencies(conn: sqlite3.Connection, wp_id: str) -> list[str]:
    """Return the WP IDs this WP depends on, ordered by the target's milestone seq, then WP seq."""
    rows = _fetch(
        conn,
        "SELECT d.depends_on_id FROM wp_dependency d JOIN wp w ON w.id = d.depends_on_id"
        " JOIN milestone m ON m.id = w.milestone_id WHERE d.wp_id = ? ORDER BY m.seq, w.seq",
        (wp_id,),
    )
    return [row[0] for row in rows]


def add_wp_dependency(conn: sqlite3.Connection, wp_id: str, depends_on_id: str) -> None:
    """Add an edge. A duplicate or a missing endpoint raises storage_error (constraint violation)."""
    with transaction(conn) as tx:
        add_wp_dependency_in_tx(Writes(tx), wp_id, depends_on_id)


def add_wp_dependency_in_tx(writes: Writes, wp_id: str, depends_on_id: str) -> None:
    """add_wp_dependency inside the caller's open transaction."""
    tx = writes.conn
    tx.execute("INSERT INTO wp_dependency (wp_id, depends_on_id) VALUES (?, ?)", (wp_id, depends_on_id))
    revision = writes.revision()
    tx.execute("UPDATE wp SET updated_revision = ? WHERE id = ?", (revision, wp_id))


def remove_wp_dependency(conn: sqlite3.Connection, wp_id: str, depends_on_id: str) -> bool:
    """Remove an edge. Returns False, and writes nothing, when the edge does not exist."""
    with transaction(conn) as tx:
        return remove_wp_dependency_in_tx(Writes(tx), wp_id, depends_on_id)


def remove_wp_dependency_in_tx(writes: Writes, wp_id: str, depends_on_id: str) -> bool:
    """remove_wp_dependency inside the caller's open transaction."""
    tx = writes.conn
    removed = tx.execute("DELETE FROM wp_dependency WHERE wp_id = ? AND depends_on_id = ?", (wp_id, depends_on_id))
    if removed.rowcount == 0:
        return False
    revision = writes.revision()
    tx.execute("UPDATE wp SET updated_revision = ? WHERE id = ?", (revision, wp_id))
    return True


def get_caveat(conn: sqlite3.Connection, caveat_id: int) -> Caveat | None:
    rows = _fetch(conn, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE id = ?", (caveat_id,))
    return Caveat(*rows[0]) if rows else None


def list_caveats(
    conn: sqlite3.Connection, *, milestone_id: str | None = None, wp_id: str | None = None
) -> list[Caveat]:
    """List the caveats attached to exactly one owner: a milestone or a WP, ordered by id."""
    if (milestone_id is None) == (wp_id is None):
        raise ValueError("list_caveats needs exactly one of milestone_id or wp_id")
    if milestone_id is not None:
        rows = _fetch(
            conn, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE milestone_id = ? ORDER BY id", (milestone_id,)
        )
    else:
        rows = _fetch(conn, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE wp_id = ? ORDER BY id", (wp_id,))
    return [Caveat(*row) for row in rows]


def insert_caveat(
    conn: sqlite3.Connection,
    *,
    kind: CaveatKind,
    text: str,
    milestone_id: str | None = None,
    wp_id: str | None = None,
) -> Caveat:
    """Attach an open caveat to exactly one owner. The schema CHECK rejects zero or two owners (storage_error)."""
    with transaction(conn) as tx:
        return insert_caveat_in_tx(Writes(tx), kind=kind, text=text, milestone_id=milestone_id, wp_id=wp_id)


def insert_caveat_in_tx(
    writes: Writes,
    *,
    kind: CaveatKind,
    text: str,
    milestone_id: str | None = None,
    wp_id: str | None = None,
) -> Caveat:
    """insert_caveat inside the caller's open transaction."""
    tx = writes.conn
    revision = writes.revision()
    inserted = tx.execute(
        "INSERT INTO caveat (milestone_id, wp_id, kind, text, state, created_revision)"
        " VALUES (?, ?, ?, ?, 'open', ?)",
        (milestone_id, wp_id, kind, text, revision),
    )
    if inserted.lastrowid is None:
        raise StoreError("internal_error", "caveat insert returned no rowid", retryable=False, details={})
    return Caveat(
        *_fetch(tx, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE id = ?", (inserted.lastrowid,), "write")[0]
    )


def update_caveat(
    conn: sqlite3.Connection,
    caveat_id: int,
    *,
    requested_state: CaveatState,
    kind: CaveatKind | None = None,
    text: str | None = None,
) -> Caveat:
    """Move an open caveat to requested_state and/or change its kind or text (None means unchanged).

    The check and the write happen under one BEGIN IMMEDIATE, so a concurrent resolve cannot be overwritten.
    A resolved caveat is terminal: any write to it raises illegal_transition, matching
    check_caveat_transition in the engine, which the server also runs before calling this. resolved_revision
    is set on resolve and left NULL otherwise, keeping the schema CHECK (state = 'resolved') = (resolved_revision
    IS NOT NULL) true. An unknown caveat_id raises unknown_id.
    """
    with transaction(conn) as tx:
        return update_caveat_in_tx(Writes(tx), caveat_id, requested_state=requested_state, kind=kind, text=text)


def update_caveat_in_tx(
    writes: Writes,
    caveat_id: int,
    *,
    requested_state: CaveatState,
    kind: CaveatKind | None = None,
    text: str | None = None,
) -> Caveat:
    """update_caveat inside the caller's open transaction; the caller's read-validate-write is one unit."""
    tx = writes.conn
    rows = _fetch(tx, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE id = ?", (caveat_id,), "write")
    if not rows:
        raise _unknown_id("caveat", caveat_id, "caveat")
    current = Caveat(*rows[0])
    if current.state == "resolved":
        raise StoreError(
            "illegal_transition",
            f"caveat {caveat_id} is resolved and cannot move to {requested_state!r} or change kind",
            retryable=False,
            details={
                "entity": "caveat",
                "id": caveat_id,
                "from": current.state,
                "to": requested_state,
            },
        )
    revision = writes.revision()
    resolved_revision = revision if requested_state == "resolved" else None
    tx.execute(
        "UPDATE caveat SET state = ?, resolved_revision = ?, kind = COALESCE(?, kind), text = COALESCE(?, text)"
        " WHERE id = ?",
        (requested_state, resolved_revision, kind, text, caveat_id),
    )
    return Caveat(*_fetch(tx, f"SELECT {_CAVEAT_COLUMNS} FROM caveat WHERE id = ?", (caveat_id,), "write")[0])
