-- 0017: the `update_app` job kind, the download of a newer Windows installer (plan 073).

-- SQLite cannot change a CHECK, so the jobs table is rebuilt (as in 0013).
CREATE TABLE jobs_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('sync', 'analyze', 'setup_engine', 'lenses', 'explain', 'drills',
    'update_app')),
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
