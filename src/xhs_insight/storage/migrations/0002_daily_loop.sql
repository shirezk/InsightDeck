-- 0002_daily_loop.sql：日常使用闭环（任务取消标记、关键词订阅规则）

ALTER TABLE tasks ADD COLUMN cancelled INTEGER NOT NULL DEFAULT 0 CHECK (cancelled IN (0,1));

CREATE TABLE watch_rules (
  id               TEXT PRIMARY KEY,
  name             TEXT NOT NULL,
  keyword          TEXT NOT NULL,
  params_json      TEXT NOT NULL,
  interval_minutes INTEGER NOT NULL CHECK (interval_minutes BETWEEN 5 AND 43200),
  enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  next_run_at      TEXT NOT NULL,
  last_run_at      TEXT,
  last_task_id     TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX idx_watch_rules_due ON watch_rules(enabled, next_run_at);
