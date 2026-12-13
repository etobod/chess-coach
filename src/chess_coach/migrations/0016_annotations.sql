-- 0016: the player's own arrows and circles on the game board, per position (plan 065, B-35).
CREATE TABLE annotations (
    game_id INTEGER NOT NULL REFERENCES games (id) ON DELETE CASCADE,
    ply INTEGER NOT NULL CHECK (ply >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('arrow', 'circle')),
    orig TEXT NOT NULL CHECK (length(orig) = 2 AND substr(orig, 1, 1) BETWEEN 'a' AND 'h'
                              AND substr(orig, 2, 1) BETWEEN '1' AND '8'),
    dest TEXT NOT NULL CHECK (length(dest) = 2 AND substr(dest, 1, 1) BETWEEN 'a' AND 'h'
                              AND substr(dest, 2, 1) BETWEEN '1' AND '8'),
    colour TEXT NOT NULL CHECK (colour IN ('primary', 'alert', 'info', 'extra')),
    CHECK ((kind = 'circle' AND dest = orig) OR (kind = 'arrow' AND dest <> orig)),
    PRIMARY KEY (game_id, ply, kind, orig, dest)
);
