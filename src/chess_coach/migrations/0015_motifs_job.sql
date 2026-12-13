-- 0015: games analysed before the motif tags existed get them once, from one `lenses` job (plan 060).
INSERT INTO jobs (kind, params_json) SELECT 'lenses', '{}'
    WHERE EXISTS (SELECT 1 FROM games WHERE analyzed_at IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM jobs WHERE kind = 'lenses' AND state = 'queued');
