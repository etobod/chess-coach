-- Every engine line's score from White's view, as a JSON list of [cp, mate] pairs, and the
-- MultiPV the engine was asked for (plan 043). Rows stored before keep NULL in both.
ALTER TABLE positions ADD COLUMN line_scores_json TEXT;
ALTER TABLE positions ADD COLUMN line_multipv INTEGER;
