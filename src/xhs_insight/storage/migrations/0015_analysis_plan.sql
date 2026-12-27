-- 自动分块与报告前费用确认：任务保存档位、方案快照与费用估算
ALTER TABLE tasks ADD COLUMN analysis_mode TEXT;
ALTER TABLE tasks ADD COLUMN analysis_plan_json TEXT;
ALTER TABLE tasks ADD COLUMN analysis_plan_status TEXT;
ALTER TABLE tasks ADD COLUMN analysis_estimated_cost REAL;
ALTER TABLE tasks ADD COLUMN analysis_actual_cost REAL;
