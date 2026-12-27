-- 数据源页面启停与优先级覆盖（重启后自动应用，不修改 config.yaml）
CREATE TABLE source_overrides (
  source_id  TEXT PRIMARY KEY,
  enabled    INTEGER NOT NULL CHECK (enabled IN (0,1)),
  priority   INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);
