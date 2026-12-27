-- 页面可调整的熔断、限流与采集预算覆盖（重启后自动应用，不修改 config.yaml）
CREATE TABLE resilience_overrides (
  id           INTEGER PRIMARY KEY CHECK (id = 1),
  payload_json TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
