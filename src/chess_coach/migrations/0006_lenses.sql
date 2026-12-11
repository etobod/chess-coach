-- 0006: one mistake category per ply of a game.

CREATE UNIQUE INDEX mistakes_game_ply ON mistakes (game_id, ply);
