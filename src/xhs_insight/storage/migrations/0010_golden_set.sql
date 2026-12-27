-- 人工维护的黄金集：每个关键词的标准痛点标题与别名，用于离线评估报告覆盖度
CREATE TABLE golden_pain_points (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  keyword      TEXT NOT NULL,
  title        TEXT NOT NULL,
  aliases_json TEXT NOT NULL DEFAULT '[]',
  created_at   TEXT NOT NULL,
  UNIQUE (keyword, title)
);
