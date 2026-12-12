-- 0013: the `drills` job kind and the candidates it has checked (plan 043).

-- SQLite cannot change a CHECK, so the jobs table is rebuilt (as in 0009).
CREATE TABLE jobs_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('sync', 'analyze', 'setup_engine', 'lenses', 'explain', 'drills')),
    params_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    done INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    stats_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    owner_pid INTEGER,
    heartbeat_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT
);

INSERT INTO jobs_new SELECT id, kind, params_json, state, done, total, message, stats_json, cancel_requested,
    owner_pid, heartbeat_at, created_at, started_at, finished_at FROM jobs;

DROP TABLE jobs;

ALTER TABLE jobs_new RENAME TO jobs;

CREATE INDEX jobs_state ON jobs (state, id);

-- Every candidate move the drills job evaluated, added or not unique, under the key of what decided
-- it (`drills.check_key`). A changed key makes the old rows stale by itself; they go with their game.
CREATE TABLE drill_checks (
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    check_key TEXT NOT NULL,
    PRIMARY KEY (game_id, ply, check_key)
);
