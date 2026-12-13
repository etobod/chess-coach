-- 0014: every answer to a drill (plan 049).

-- One row per answer, a Try again included: the local date it was given, whether it was right and
-- how many hints it took. Answers go with their drill, and so with its game.
CREATE TABLE drill_answers (
    id INTEGER PRIMARY KEY,
    drill_id INTEGER NOT NULL REFERENCES drills (id) ON DELETE CASCADE,
    answered_on TEXT NOT NULL,
    correct INTEGER NOT NULL CHECK (correct IN (0, 1)),
    hints INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX drill_answers_on ON drill_answers (answered_on);
