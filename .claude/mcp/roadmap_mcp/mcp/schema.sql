-- Roadmap MCP store, schema version 1 (baseline).
-- Applied by the store migration runner inside one BEGIN IMMEDIATE transaction that also
-- sets user_version. Do not add BEGIN/COMMIT here; the runner owns the transaction.
-- Stdlib sqlite3 only: no generated columns, STRICT tables, or RETURNING clauses.
-- Connection pragmas (journal_mode=WAL, busy_timeout, foreign_keys=ON) are set by the store, not here.

-- Singleton state. revision is incremented once per committed write transaction; roadmap_poll returns it.
CREATE TABLE roadmap_state (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
INSERT INTO roadmap_state (id, revision) VALUES (1, 0);

-- Milestone ID series. milestone_short allocates M1..M999; milestone_long allocates M1000 and up.
-- max_value NULL means unbounded.
CREATE TABLE id_counter (
    series     TEXT PRIMARY KEY CHECK (series IN ('milestone_short', 'milestone_long')),
    next_value INTEGER NOT NULL CHECK (next_value >= 1),
    max_value  INTEGER CHECK (max_value IS NULL OR max_value >= 1),
    CHECK (max_value IS NULL OR next_value <= max_value + 1),
    CHECK (series <> 'milestone_long' OR next_value >= 1000)
);
INSERT INTO id_counter (series, next_value, max_value) VALUES
    ('milestone_short', 1, 999),
    ('milestone_long', 1000, NULL);

CREATE TABLE milestone (
    id               TEXT PRIMARY KEY,
    seq              INTEGER NOT NULL UNIQUE,
    id_series        TEXT NOT NULL REFERENCES id_counter (series) ON DELETE RESTRICT,
    title            TEXT NOT NULL CHECK (length(title) > 0),
    mtype            TEXT NOT NULL CHECK (mtype IN ('build', 'audit')),
    status           TEXT NOT NULL CHECK (status IN ('planned', 'in-progress', 'done', 'blocked', 'dropped')),
    description      TEXT NOT NULL DEFAULT '',
    next_wp_seq      INTEGER NOT NULL DEFAULT 1 CHECK (next_wp_seq >= 1),
    updated_revision INTEGER NOT NULL CHECK (updated_revision >= 0),
    CHECK (id = 'M' || seq),
    CHECK ((id_series = 'milestone_short' AND seq BETWEEN 1 AND 999)
        OR (id_series = 'milestone_long' AND seq >= 1000))
);

-- WP IDs are <milestone>.WP<seq>. seq comes from milestone.next_wp_seq and is never reused;
-- a dropped WP keeps its row and its status is set to 'dropped'.
CREATE TABLE wp (
    id               TEXT PRIMARY KEY,
    milestone_id     TEXT NOT NULL REFERENCES milestone (id) ON DELETE RESTRICT,
    seq              INTEGER NOT NULL CHECK (seq >= 1),
    title            TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 60),
    kind             TEXT NOT NULL CHECK (kind IN ('build', 'audit', 'review')),
    depth            TEXT NOT NULL CHECK (depth IN ('surface', 'full')),
    scope            TEXT NOT NULL DEFAULT '',
    calls            INTEGER CHECK (calls IS NULL OR calls >= 0),
    status           TEXT NOT NULL CHECK (status IN ('todo', 'done', 'blocked', 'dropped')),
    updated_revision INTEGER NOT NULL CHECK (updated_revision >= 0),
    UNIQUE (milestone_id, seq),
    CHECK (id = milestone_id || '.WP' || seq)
);

-- Edge (milestone_id depends on depends_on_id). Cycle and missing-ID checks are engine work (M3).
CREATE TABLE milestone_dependency (
    milestone_id    TEXT NOT NULL REFERENCES milestone (id) ON DELETE RESTRICT,
    depends_on_id   TEXT NOT NULL REFERENCES milestone (id) ON DELETE RESTRICT,
    PRIMARY KEY (milestone_id, depends_on_id),
    CHECK (milestone_id <> depends_on_id)
);

-- Edge (wp_id depends on depends_on_id). A WP may depend on a WP in another milestone.
CREATE TABLE wp_dependency (
    wp_id         TEXT NOT NULL REFERENCES wp (id) ON DELETE RESTRICT,
    depends_on_id TEXT NOT NULL REFERENCES wp (id) ON DELETE RESTRICT,
    PRIMARY KEY (wp_id, depends_on_id),
    CHECK (wp_id <> depends_on_id)
);

-- A caveat attaches to exactly one of a milestone or a WP. Caveat states and gate effects are
-- defined by docs/roadmap-mcp-errors-caveats.md (WP4); this table stores what that model needs.
CREATE TABLE caveat (
    id                INTEGER PRIMARY KEY,
    milestone_id      TEXT REFERENCES milestone (id) ON DELETE RESTRICT,
    wp_id             TEXT REFERENCES wp (id) ON DELETE RESTRICT,
    kind              TEXT NOT NULL CHECK (kind IN ('blocker', 'risk', 'note')),
    text              TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 500),
    state             TEXT NOT NULL CHECK (state IN ('open', 'resolved')),
    created_revision  INTEGER NOT NULL CHECK (created_revision >= 0),
    resolved_revision INTEGER CHECK (resolved_revision IS NULL OR resolved_revision >= 0),
    CHECK ((milestone_id IS NULL) <> (wp_id IS NULL)),
    CHECK ((state = 'resolved') = (resolved_revision IS NOT NULL))
);

CREATE INDEX milestone_dependency_reverse ON milestone_dependency (depends_on_id);
CREATE INDEX wp_dependency_reverse ON wp_dependency (depends_on_id);
CREATE INDEX caveat_milestone ON caveat (milestone_id);
CREATE INDEX caveat_wp ON caveat (wp_id);

PRAGMA user_version = 1;
