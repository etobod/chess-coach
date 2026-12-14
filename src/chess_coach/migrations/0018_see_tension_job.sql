-- 0018: games analysed before plan 083 get their tension (SEE rule) and hanging-piece tags recomputed once, from one `lenses` job.
INSERT INTO jobs (kind, params_json) SELECT 'lenses', '{}'
    WHERE EXISTS (SELECT 1 FROM games WHERE analyzed_at IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM jobs WHERE kind = 'lenses' AND state = 'queued');
