-- 0010: the coach reviews of the player's plan notes (plan 029, D-10).

-- One review per input: the hash covers the dossier (the note included), the prompt version, the
-- model and the language, so an edited note is a new row. The category is one of the two plan
-- categories, or `none` for a sound plan. Rows go with their game.
CREATE TABLE note_reviews (
    id INTEGER PRIMARY KEY,
    input_hash TEXT NOT NULL UNIQUE,
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    category TEXT CHECK (category IN ('aimless_plan', 'ignoring_opponent_plan', 'none')),
    agrees INTEGER CHECK (agrees IN (0, 1)),
    language TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed_check', 'refused')),
    text TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX note_reviews_game ON note_reviews (game_id, ply);
