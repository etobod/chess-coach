-- 0012: drills from the player's own mistakes (plan 043).

-- One drill per move of a game: the position before the move, the best move the drill expects,
-- its Leitner box and the day it is due (ISO date). `source` says whether the drills job added it
-- or the player did from the mistakes explorer. Drills go with their game.
CREATE TABLE drills (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    fen TEXT NOT NULL,
    best_move_uci TEXT NOT NULL,
    box INTEGER NOT NULL DEFAULT 1,
    due_on TEXT NOT NULL,
    reviews INTEGER NOT NULL DEFAULT 0,
    last_reviewed_on TEXT,
    source TEXT NOT NULL CHECK (source IN ('auto', 'manual')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (game_id, ply)
);

CREATE INDEX drills_due ON drills (due_on);
