-- 0019: the idea of a drill's best move, written by Claude (plan 087, B-12).

-- One text per input: the hash covers the dossier, the prompt version, the model and the language, so a
-- changed input is a new row. Rows go with their drill.
CREATE TABLE drill_ideas (
    id INTEGER PRIMARY KEY,
    drill_id INTEGER NOT NULL REFERENCES drills (id) ON DELETE CASCADE,
    input_hash TEXT NOT NULL UNIQUE,
    language TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed_check', 'refused')),
    text TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX drill_ideas_drill ON drill_ideas (drill_id);
