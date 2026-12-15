-- 0022: drills whose idea call failed (plan 093, AC-16).

-- One row per drill whose last idea call failed (`bad_request`, `other`) under this prompt version and model.
-- Training shows the idea as not written and the AI pass does not ask again until the prompt version or the
-- model changes; a stored idea removes the row.
CREATE TABLE drill_idea_failures (
    drill_id INTEGER PRIMARY KEY REFERENCES drills (id) ON DELETE CASCADE,
    prompt_version INTEGER NOT NULL,
    model TEXT NOT NULL,
    failed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
