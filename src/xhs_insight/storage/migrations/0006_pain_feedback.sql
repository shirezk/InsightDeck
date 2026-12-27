-- 报告痛点人工反馈（有用 / 无用），按提示词版本统计用于质量评估
CREATE TABLE pain_feedback (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id        TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  pain_rank      INTEGER NOT NULL,
  pain_title     TEXT NOT NULL,
  verdict        TEXT NOT NULL CHECK (verdict IN ('useful','useless')),
  prompt_version TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  UNIQUE(task_id, pain_rank)
);
CREATE INDEX idx_feedback_task ON pain_feedback(task_id);
