-- 报告历史版本：同一任务多次生成 / 重新分析时保留旧报告
CREATE TABLE report_history (
  report_id             TEXT PRIMARY KEY,
  task_id               TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  status                TEXT NOT NULL,
  markdown              TEXT NOT NULL,
  json                  TEXT NOT NULL,
  file_path_md          TEXT NOT NULL,
  file_path_json        TEXT NOT NULL,
  created_at            TEXT NOT NULL,
  template_id           TEXT NOT NULL DEFAULT 'pain_point',
  template_version      TEXT NOT NULL DEFAULT '1.0',
  template_params_json  TEXT NOT NULL DEFAULT '{}',
  prompt_version        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_report_history_task ON report_history(task_id, created_at DESC);

-- 回填当前已存在的报告，保证升级后至少保留现有版本
INSERT OR IGNORE INTO report_history (
  report_id, task_id, status, markdown, json, file_path_md, file_path_json,
  created_at, template_id, template_version, template_params_json, prompt_version
)
SELECT id, task_id, status, markdown, json, file_path_md, file_path_json,
       created_at, template_id, template_version, template_params_json, prompt_version
FROM reports;
