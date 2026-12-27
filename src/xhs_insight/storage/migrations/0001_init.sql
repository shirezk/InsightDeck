-- 0001_init.sql：xhs-insight 初始化表结构（对应 PRD 第 6 章）

-- 任务表：一次 collect / run / 手动发起分析的完整生命周期
CREATE TABLE tasks (
  id                      TEXT PRIMARY KEY,
  keyword                 TEXT NOT NULL,
  mode                    TEXT NOT NULL CHECK (mode IN ('collect','run')),
  status                  TEXT NOT NULL CHECK (status IN (
                            'pending','collecting','collected','needs_manual_input',
                            'analyzing','analyzed','report_ready','partial_report','failed')),
  params_json             TEXT NOT NULL,
  cache_key               TEXT,
  cache_hit               INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0,1)),
  cached_from_task_id     TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  source_policy           TEXT NOT NULL DEFAULT 'default',
  degraded                INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0,1)),
  sources_tried           TEXT NOT NULL DEFAULT '[]',
  source_used             TEXT,
  fallback_reason         TEXT NOT NULL DEFAULT 'NONE' CHECK (fallback_reason IN (
                            'NONE','PRIMARY_FAILED','QUALITY_INSUFFICIENT','DEADLINE_REACHED',
                            'MANUAL_IMPORT','ALL_SOURCES_FAILED','SINGLE_SOURCE_FAILED')),
  notes_count             INTEGER NOT NULL DEFAULT 0,
  comments_count          INTEGER NOT NULL DEFAULT 0,
  quality_score           REAL,
  quality_components_json TEXT,
  stale                   INTEGER NOT NULL DEFAULT 0 CHECK (stale IN (0,1)),
  truncated               INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0,1)),
  llm_degraded            INTEGER NOT NULL DEFAULT 0 CHECK (llm_degraded IN (0,1)),
  prompt_tokens           INTEGER NOT NULL DEFAULT 0,
  completion_tokens       INTEGER NOT NULL DEFAULT 0,
  error_summary           TEXT,
  created_at              TEXT NOT NULL,
  updated_at              TEXT NOT NULL,
  finished_at             TEXT
);
CREATE INDEX idx_tasks_keyword_created ON tasks(keyword, created_at DESC);
CREATE INDEX idx_tasks_status          ON tasks(status);
CREATE INDEX idx_tasks_cache_key       ON tasks(cache_key);

-- 缓存表：只保存指向未降级任务的引用，TTL 到期或源任务删除即失效
CREATE TABLE cache_entries (
  cache_key       TEXT PRIMARY KEY,
  source_task_id  TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  keyword         TEXT NOT NULL,
  source_used     TEXT NOT NULL,
  quality_score   REAL NOT NULL,
  created_at      TEXT NOT NULL,
  expires_at      TEXT NOT NULL
);
CREATE INDEX idx_cache_expires ON cache_entries(expires_at);

-- 笔记表：脱敏后的统一模型，按任务隔离
CREATE TABLE notes (
  task_id          TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  note_id          TEXT NOT NULL,
  source           TEXT NOT NULL,
  title            TEXT NOT NULL,
  content          TEXT NOT NULL,
  content_truncated INTEGER NOT NULL DEFAULT 0 CHECK (content_truncated IN (0,1)),
  url              TEXT,
  author_hash      TEXT,
  published_at     TEXT,
  liked            INTEGER NOT NULL DEFAULT 0,
  collected        INTEGER NOT NULL DEFAULT 0,
  commented        INTEGER NOT NULL DEFAULT 0,
  content_hash     TEXT NOT NULL,
  collected_at     TEXT NOT NULL,
  PRIMARY KEY (task_id, note_id)
);
CREATE INDEX idx_notes_task_hash ON notes(task_id, content_hash);

-- 评论表：note_id 必须指向本任务已存在的笔记或占位笔记
CREATE TABLE comments (
  task_id      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  comment_id   TEXT NOT NULL,
  note_id      TEXT NOT NULL,
  source       TEXT NOT NULL,
  content      TEXT NOT NULL,
  like_count   INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT,
  content_hash TEXT NOT NULL,
  is_noise     INTEGER NOT NULL DEFAULT 0 CHECK (is_noise IN (0,1)),
  collected_at TEXT NOT NULL,
  PRIMARY KEY (task_id, comment_id),
  FOREIGN KEY (task_id, note_id) REFERENCES notes(task_id, note_id) ON DELETE CASCADE
);
CREATE INDEX idx_comments_task_note ON comments(task_id, note_id);
CREATE INDEX idx_comments_task_noise ON comments(task_id, is_noise);

-- 源尝试记录
CREATE TABLE source_attempts (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id              TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  source_id            TEXT NOT NULL,
  attempt_order        INTEGER NOT NULL,
  started_at           TEXT NOT NULL,
  finished_at          TEXT,
  outcome              TEXT NOT NULL CHECK (outcome IN (
                         'success','partial','failed','skipped_breaker_open',
                         'skipped_local_rate_limit','skipped_deadline')),
  error_type           TEXT,
  error_detail         TEXT,
  notes_raw            INTEGER NOT NULL DEFAULT 0,
  comments_raw         INTEGER NOT NULL DEFAULT 0,
  notes_valid          INTEGER NOT NULL DEFAULT 0,
  comments_valid       INTEGER NOT NULL DEFAULT 0,
  quality_score        REAL,
  breaker_state_before TEXT,
  breaker_state_after  TEXT,
  latency_ms           INTEGER
);
CREATE INDEX idx_attempts_task ON source_attempts(task_id);
CREATE INDEX idx_attempts_source_time ON source_attempts(source_id, started_at);

-- 源健康状态
CREATE TABLE source_health (
  source_id                 TEXT PRIMARY KEY,
  state                     TEXT NOT NULL DEFAULT 'CLOSED' CHECK (state IN ('CLOSED','OPEN','HALF_OPEN')),
  consecutive_failures      INTEGER NOT NULL DEFAULT 0,
  consecutive_soft_failures INTEGER NOT NULL DEFAULT 0,
  half_open_successes       INTEGER NOT NULL DEFAULT 0,
  opened_at                 TEXT,
  next_probe_at             TEXT,
  last_error                TEXT,
  last_error_type           TEXT,
  last_success_at           TEXT,
  last_request_at           TEXT,
  manual_reset_required     INTEGER NOT NULL DEFAULT 0 CHECK (manual_reset_required IN (0,1)),
  updated_at                TEXT NOT NULL
);

-- 熔断事件
CREATE TABLE breaker_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id  TEXT NOT NULL,
  event      TEXT NOT NULL CHECK (event IN ('SUCCESS','FAILURE','SOFT_FAILURE','STATE_CHANGE','PROBE','RESET')),
  error_type TEXT,
  detail     TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_breaker_events_source_time ON breaker_events(source_id, created_at);

-- 限流窗口计数
CREATE TABLE rate_limit_counters (
  source_id    TEXT NOT NULL,
  window_type  TEXT NOT NULL CHECK (window_type IN ('minute','hour','day')),
  window_start TEXT NOT NULL,
  count        INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (source_id, window_type, window_start)
);

-- 报告表
CREATE TABLE reports (
  id             TEXT PRIMARY KEY,
  task_id        TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
  status         TEXT NOT NULL CHECK (status IN ('complete','partial')),
  markdown       TEXT NOT NULL,
  json           TEXT NOT NULL,
  file_path_md   TEXT NOT NULL,
  file_path_json TEXT NOT NULL,
  created_at     TEXT NOT NULL
);

-- 痛点表
CREATE TABLE pain_points (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  rank                INTEGER NOT NULL,
  title               TEXT NOT NULL,
  description         TEXT NOT NULL,
  persona             TEXT,
  scenario            TEXT,
  complaint           TEXT,
  current_alternative TEXT,
  willingness_signal  TEXT CHECK (willingness_signal IN ('none','weak','medium','strong')),
  frequency           INTEGER NOT NULL DEFAULT 0,
  intensity           INTEGER NOT NULL CHECK (intensity BETWEEN 1 AND 5),
  solution_gap        INTEGER NOT NULL CHECK (solution_gap BETWEEN 1 AND 5),
  opportunity_score   REAL NOT NULL,
  evidence_json       TEXT NOT NULL,
  created_at          TEXT NOT NULL,
  UNIQUE (task_id, rank)
);
CREATE INDEX idx_pain_task_score ON pain_points(task_id, opportunity_score DESC);

-- LLM 调用明细
CREATE TABLE llm_calls (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id           TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  stage             TEXT NOT NULL CHECK (stage IN ('extract','cluster','report','repair')),
  chunk_index       INTEGER,
  model             TEXT NOT NULL,
  is_fallback       INTEGER NOT NULL DEFAULT 0 CHECK (is_fallback IN (0,1)),
  attempt           INTEGER NOT NULL DEFAULT 1,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms        INTEGER,
  status            TEXT NOT NULL CHECK (status IN (
                      'ok','invalid_output','timeout','rate_limited','http_error','budget_exceeded')),
  error_detail      TEXT,
  created_at        TEXT NOT NULL
);
CREATE INDEX idx_llm_task ON llm_calls(task_id);

-- 手动导入审计
CREATE TABLE manual_imports (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id           TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  file_name         TEXT,
  file_hash         TEXT,
  format            TEXT NOT NULL CHECK (format IN ('csv','json','text')),
  rows_total        INTEGER NOT NULL DEFAULT 0,
  notes_imported    INTEGER NOT NULL DEFAULT 0,
  comments_imported INTEGER NOT NULL DEFAULT 0,
  rows_duplicate    INTEGER NOT NULL DEFAULT 0,
  rows_rejected     INTEGER NOT NULL DEFAULT 0,
  error_summary     TEXT,
  created_at        TEXT NOT NULL
);
CREATE INDEX idx_manual_task ON manual_imports(task_id);
