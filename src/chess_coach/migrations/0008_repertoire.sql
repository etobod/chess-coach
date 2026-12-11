-- 0008: where each analysed game first left the player's repertoire (at most one row per game).

CREATE TABLE repertoire_exits (
    game_id INTEGER PRIMARY KEY REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    by_player INTEGER NOT NULL,
    san TEXT NOT NULL,
    uci TEXT NOT NULL,
    repertoire_moves_json TEXT NOT NULL DEFAULT '[]'
);
