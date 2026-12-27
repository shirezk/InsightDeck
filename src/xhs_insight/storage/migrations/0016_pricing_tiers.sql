-- 分时段 / 缓存命中计价：记录每次调用缓存用量、时段与当次单价快照
ALTER TABLE llm_calls ADD COLUMN cache_hit_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_calls ADD COLUMN cache_miss_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_calls ADD COLUMN pricing_period TEXT;
ALTER TABLE llm_calls ADD COLUMN pricing_snapshot_json TEXT;
