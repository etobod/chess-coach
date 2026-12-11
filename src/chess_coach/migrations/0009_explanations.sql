-- 0009: Claude explanations of mistakes, the spend of every Claude call, and the `explain` job kind.

-- One explanation per input: the hash covers the dossier, the prompt version, the model and the
-- language, so a changed input is a new row. Rows go with their game.
CREATE TABLE explanations (
    id INTEGER PRIMARY KEY,
    input_hash TEXT NOT NULL UNIQUE,
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    category TEXT NOT NULL,
    language TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed_check', 'refused')),
    text TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX explanations_game ON explanations (game_id, ply);

-- Every paid call. `game_id` and `ply` have no foreign key: deleting a game must not lower the
-- month's spend, which the budget is checked against.
CREATE TABLE ai_usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL,
    game_id INTEGER,
    ply INTEGER
);

CREATE INDEX ai_usage_at ON ai_usage (at);

-- The `explain` job kind. SQLite cannot change a CHECK, so the table is rebuilt (as in 0007).
CREATE TABLE jobs_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('sync', 'analyze', 'setup_engine', 'lenses', 'explain')),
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
