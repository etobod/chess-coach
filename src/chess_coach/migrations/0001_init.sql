-- 0001: profiles, games, moves, engine cache, mistakes, notes, reports.

CREATE TABLE profiles (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL CHECK (source IN ('chesscom', 'lichess')),
    username TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (source, username)
);

CREATE TABLE games (
    id INTEGER PRIMARY KEY,
    profile_id INTEGER NOT NULL REFERENCES profiles (id) ON DELETE CASCADE,
    source_game_id TEXT NOT NULL,
    url TEXT,
    played_at TEXT,
    color TEXT CHECK (color IN ('white', 'black')),
    result TEXT,
    termination TEXT,
    time_class TEXT,
    time_control TEXT,
    rated INTEGER,
    player_rating INTEGER,
    opponent_name TEXT,
    opponent_rating INTEGER,
    eco TEXT,
    opening_name TEXT,
    pgn TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (profile_id, source_game_id)
);

CREATE INDEX games_profile_played ON games (profile_id, played_at);

CREATE TABLE moves (
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    color TEXT NOT NULL CHECK (color IN ('white', 'black')),
    san TEXT NOT NULL,
    uci TEXT NOT NULL,
    fen_before TEXT NOT NULL,
    clock_after REAL,
    time_spent REAL,
    tension INTEGER,
    eval_before_cp INTEGER,
    eval_before_mate INTEGER,
    eval_after_cp INTEGER,
    eval_after_mate INTEGER,
    best_move_uci TEXT,
    win_before REAL,
    win_after REAL,
    win_drop REAL,
    quality TEXT CHECK (quality IN ('inaccuracy', 'mistake', 'blunder')),
    PRIMARY KEY (game_id, ply)
);

CREATE TABLE positions (
    fen_key TEXT NOT NULL,
    engine_key TEXT NOT NULL,
    depth INTEGER NOT NULL,
    score_cp INTEGER,
    score_mate INTEGER,
    best_move_uci TEXT,
    pv_uci TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (fen_key, engine_key)
);

CREATE TABLE mistakes (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    lens TEXT NOT NULL,
    category TEXT,
    severity TEXT,
    details_json TEXT
);

CREATE INDEX mistakes_game ON mistakes (game_id, ply);

CREATE TABLE notes (
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (game_id, ply)
);

CREATE TABLE reports (
    id INTEGER PRIMARY KEY,
    profile_id INTEGER NOT NULL REFERENCES profiles (id) ON DELETE CASCADE,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    content_json TEXT NOT NULL
);
