-- 0004: when a game was analysed and with which engine key.

ALTER TABLE games ADD COLUMN analyzed_at TEXT;
ALTER TABLE games ADD COLUMN analysis_engine_key TEXT;
