-- 0023: mistakes that share another owner's explanation (plan 093, AC-19).

-- One row per mistake with no explanation row of its own whose dossier matched another owner's text. The check
-- at app start skips these mistakes without building their game's facts; a new analysis of the game (new
-- mistake rows) or a replaced text removes the row, so the mistake is checked again.
CREATE TABLE mistake_shared_texts (
    mistake_id INTEGER PRIMARY KEY REFERENCES mistakes (id) ON DELETE CASCADE,
    explanation_id INTEGER NOT NULL REFERENCES explanations (id) ON DELETE CASCADE
);

CREATE INDEX mistake_shared_texts_explanation ON mistake_shared_texts (explanation_id);
