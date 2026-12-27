-- 0011_analysis_templates.sql：多模板分析、复用语料、通用发现与标签

ALTER TABLE tasks ADD COLUMN template_id TEXT NOT NULL DEFAULT 'pain_point';
ALTER TABLE tasks ADD COLUMN template_version TEXT NOT NULL DEFAULT '1.0';
ALTER TABLE tasks ADD COLUMN template_params_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE tasks ADD COLUMN corpus_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL;
CREATE INDEX idx_tasks_template ON tasks(template_id);
CREATE INDEX idx_tasks_corpus ON tasks(corpus_task_id);

ALTER TABLE reports ADD COLUMN template_id TEXT NOT NULL DEFAULT 'pain_point';
ALTER TABLE reports ADD COLUMN template_version TEXT NOT NULL DEFAULT '1.0';
ALTER TABLE reports ADD COLUMN template_params_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE reports ADD COLUMN prompt_version TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_reports_template ON reports(template_id);

CREATE TABLE report_templates (
  template_id           TEXT NOT NULL,
  version               TEXT NOT NULL,
  name                  TEXT NOT NULL,
  description           TEXT NOT NULL DEFAULT '',
  priority              TEXT NOT NULL DEFAULT 'P1' CHECK (priority IN ('P0','P1','P2')),
  is_current            INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
  enabled               INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  supports_demo         INTEGER NOT NULL DEFAULT 0 CHECK (supports_demo IN (0,1)),
  result_label          TEXT NOT NULL DEFAULT '核心发现',
  input_schema_json     TEXT NOT NULL,
  thresholds_json       TEXT NOT NULL DEFAULT '{}',
  prompt_version        TEXT NOT NULL,
  output_schema_version TEXT NOT NULL,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL,
  PRIMARY KEY (template_id, version)
);
CREATE INDEX idx_report_templates_current
  ON report_templates(template_id, is_current, enabled);

CREATE TABLE report_findings (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id          TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  template_id      TEXT NOT NULL,
  template_version TEXT NOT NULL,
  section_key      TEXT NOT NULL DEFAULT 'main',
  item_type        TEXT NOT NULL,
  dedupe_key       TEXT NOT NULL,
  rank             INTEGER NOT NULL DEFAULT 0,
  title            TEXT NOT NULL,
  summary          TEXT NOT NULL DEFAULT '',
  entity           TEXT,
  category         TEXT,
  severity         TEXT,
  frequency        INTEGER NOT NULL DEFAULT 0,
  score            REAL,
  payload_json     TEXT NOT NULL DEFAULT '{}',
  evidence_json    TEXT NOT NULL DEFAULT '[]',
  created_at       TEXT NOT NULL,
  UNIQUE(task_id, template_id, section_key, dedupe_key)
);
CREATE INDEX idx_findings_task_section_rank
  ON report_findings(task_id, template_id, section_key, rank);
CREATE INDEX idx_findings_entity
  ON report_findings(task_id, template_id, entity);

CREATE TABLE corpus_tags (
  task_id      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  platform     TEXT NOT NULL,
  content_type TEXT NOT NULL CHECK (content_type IN ('note','comment')),
  content_id   TEXT NOT NULL,
  template_id  TEXT NOT NULL,
  tag_type     TEXT NOT NULL,
  tag_value    TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  PRIMARY KEY(task_id, platform, content_type, content_id, template_id, tag_type, tag_value)
);
CREATE INDEX idx_corpus_tags_filter
  ON corpus_tags(task_id, template_id, tag_type, tag_value);
CREATE INDEX idx_corpus_tags_content
  ON corpus_tags(task_id, platform, content_type, content_id);

ALTER TABLE llm_calls ADD COLUMN template_id TEXT NOT NULL DEFAULT 'pain_point';
CREATE INDEX idx_llm_task_template ON llm_calls(task_id, template_id);

ALTER TABLE watch_rules ADD COLUMN template_id TEXT NOT NULL DEFAULT 'pain_point';
ALTER TABLE watch_rules ADD COLUMN template_params_json TEXT NOT NULL DEFAULT '{}';

CREATE TABLE watch_rule_runs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  rule_id  TEXT NOT NULL REFERENCES watch_rules(id) ON DELETE CASCADE,
  task_id  TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  run_at   TEXT NOT NULL,
  status   TEXT NOT NULL DEFAULT 'created'
             CHECK (status IN ('created','running','succeeded','failed','degraded')),
  UNIQUE(rule_id, task_id)
);
CREATE INDEX idx_watch_rule_runs_rule_time
  ON watch_rule_runs(rule_id, run_at DESC);

CREATE TABLE report_finding_feedback (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id        TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  finding_id     INTEGER REFERENCES report_findings(id) ON DELETE SET NULL,
  template_id    TEXT NOT NULL,
  item_key       TEXT NOT NULL,
  verdict        TEXT NOT NULL CHECK (verdict IN ('useful','useless')),
  prompt_version TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  UNIQUE(task_id, template_id, item_key)
);
CREATE INDEX idx_finding_feedback_task
  ON report_finding_feedback(task_id, template_id);
