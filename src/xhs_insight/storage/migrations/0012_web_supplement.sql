-- 0012_web_supplement.sql：DeepSeek 网页搜索与抓取补充缓存及执行追踪

CREATE TABLE web_search_cache (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  provider      TEXT NOT NULL DEFAULT 'deepseek',
  cache_key     TEXT NOT NULL UNIQUE,
  query         TEXT NOT NULL,
  query_kind    TEXT NOT NULL DEFAULT '',
  count         INTEGER NOT NULL DEFAULT 5,
  need_content  INTEGER NOT NULL DEFAULT 0 CHECK (need_content IN (0,1)),
  payload_json  TEXT NOT NULL DEFAULT '[]',
  fetched_at    TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  hit_count     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_web_search_cache_expires ON web_search_cache(expires_at);

CREATE TABLE web_fetch_cache (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  provider      TEXT NOT NULL DEFAULT 'deepseek',
  url_hash      TEXT NOT NULL UNIQUE,
  url           TEXT NOT NULL,
  title         TEXT NOT NULL DEFAULT '',
  content_md    TEXT NOT NULL DEFAULT '',
  fetched_at    TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  hit_count     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_web_fetch_cache_expires ON web_fetch_cache(expires_at);

CREATE TABLE web_supplement_traces (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id       TEXT NOT NULL DEFAULT '',
  template_id   TEXT NOT NULL DEFAULT '',
  entity_key    TEXT NOT NULL DEFAULT '',
  request_kind  TEXT NOT NULL DEFAULT 'search' CHECK (request_kind IN ('search','fetch')),
  query_kind    TEXT NOT NULL DEFAULT '',
  query_text    TEXT NOT NULL DEFAULT '',
  provider      TEXT NOT NULL DEFAULT 'deepseek',
  status        TEXT NOT NULL DEFAULT 'ok',
  error_code    TEXT NOT NULL DEFAULT '',
  result_count  INTEGER NOT NULL DEFAULT 0,
  kept_count    INTEGER NOT NULL DEFAULT 0,
  latency_ms    INTEGER NOT NULL DEFAULT 0,
  cache_hit     INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0,1)),
  cost_cny      REAL NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL
);
CREATE INDEX idx_web_supplement_traces_task ON web_supplement_traces(task_id);
CREATE INDEX idx_web_supplement_traces_created ON web_supplement_traces(created_at);
