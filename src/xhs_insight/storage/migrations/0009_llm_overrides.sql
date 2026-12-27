-- 页面可调整的 LLM 模型与预算覆盖（重启后自动应用，不修改 config.yaml，不保存 API Key）
CREATE TABLE llm_overrides (
  id           INTEGER PRIMARY KEY CHECK (id = 1),
  payload_json TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
