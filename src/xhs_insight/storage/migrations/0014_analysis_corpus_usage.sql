-- 记录每次分析实际进入语料分块的笔记 / 评论数量与分块配置，供报告展示数据覆盖范围
ALTER TABLE tasks ADD COLUMN analysis_notes_used INTEGER;
ALTER TABLE tasks ADD COLUMN analysis_comments_used INTEGER;
ALTER TABLE tasks ADD COLUMN analysis_chunks INTEGER;
ALTER TABLE tasks ADD COLUMN analysis_chunk_limit INTEGER;
ALTER TABLE tasks ADD COLUMN analysis_chunk_token_budget INTEGER;
