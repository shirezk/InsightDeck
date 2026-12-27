-- 0013_web_supplement_overrides.sql：网页搜索与抓取补充的页面配置覆盖

CREATE TABLE web_supplement_overrides (
  id           INTEGER PRIMARY KEY CHECK (id = 1),
  payload_json TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
