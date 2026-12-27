-- 公司口碑与背调：任务级工商信息事实与来源
CREATE TABLE task_company_facts (
  task_id                     TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  company_name                TEXT NOT NULL,
  unified_social_credit_code  TEXT NOT NULL DEFAULT '',
  company_type                TEXT NOT NULL DEFAULT '',
  legal_representative        TEXT NOT NULL DEFAULT '',
  registered_capital          TEXT NOT NULL DEFAULT '',
  paid_in_capital             TEXT NOT NULL DEFAULT '',
  establishment_date          TEXT NOT NULL DEFAULT '',
  business_status             TEXT NOT NULL DEFAULT '',
  registration_authority      TEXT NOT NULL DEFAULT '',
  registered_address          TEXT NOT NULL DEFAULT '',
  business_scope              TEXT NOT NULL DEFAULT '',
  shareholders_json           TEXT NOT NULL DEFAULT '[]',
  key_personnel_json          TEXT NOT NULL DEFAULT '[]',
  risk_items_json             TEXT NOT NULL DEFAULT '[]',
  social_insurance_count      TEXT NOT NULL DEFAULT '',
  verification_status         TEXT NOT NULL DEFAULT 'unverified',
  query_mode                  TEXT NOT NULL DEFAULT 'off',
  verified_at                 TEXT,
  created_at                  TEXT NOT NULL,
  updated_at                  TEXT NOT NULL
);

CREATE INDEX idx_task_company_facts_name ON task_company_facts(company_name);

CREATE TABLE task_company_fact_sources (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id              TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  field_name           TEXT NOT NULL DEFAULT '',
  url                  TEXT NOT NULL,
  title                TEXT NOT NULL DEFAULT '',
  publisher            TEXT NOT NULL DEFAULT '',
  published_at         TEXT NOT NULL DEFAULT '',
  accessed_at          TEXT NOT NULL DEFAULT '',
  verification_status  TEXT NOT NULL DEFAULT 'candidate',
  note                 TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL
);

CREATE INDEX idx_task_company_fact_sources_task
  ON task_company_fact_sources(task_id, field_name);
