-- 0021: a note review names the note text it reviewed (plan 093, AC-09).

-- The SHA-256 of the note text the review was asked for. A review found by its note rather than by its
-- dossier (after a `notes.*` change) must be of the note's current text: a review of the old text that was
-- stored after an edit is not taken for the new one. NULL for reviews written before this column.
ALTER TABLE note_reviews ADD COLUMN note_hash TEXT;
