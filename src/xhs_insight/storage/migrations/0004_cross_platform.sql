-- 0004_cross_platform.sql：跨平台分析（痛点平台分布与范围标记）

ALTER TABLE pain_points ADD COLUMN platform_distribution_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE pain_points ADD COLUMN platform_scope TEXT NOT NULL DEFAULT '';
