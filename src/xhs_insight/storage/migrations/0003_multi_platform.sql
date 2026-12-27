-- 0003_multi_platform.sql：多平台底座（platform 维度、内容形态、平台级采集统计）

PRAGMA foreign_keys = OFF;

CREATE TABLE notes_new (
  task_id           TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  platform          TEXT NOT NULL DEFAULT 'xiaohongshu',
  note_id           TEXT NOT NULL,
  source            TEXT NOT NULL,
  title             TEXT NOT NULL,
  content           TEXT NOT NULL,
  content_truncated INTEGER NOT NULL DEFAULT 0 CHECK (content_truncated IN (0,1)),
  content_type      TEXT NOT NULL DEFAULT 'note',
  transcript        TEXT,
  url               TEXT,
  author_hash       TEXT,
  published_at      TEXT,
  liked             INTEGER NOT NULL DEFAULT 0,
  collected         INTEGER NOT NULL DEFAULT 0,
  commented         INTEGER NOT NULL DEFAULT 0,
  content_hash      TEXT NOT NULL,
  collected_at      TEXT NOT NULL,
  PRIMARY KEY (task_id, platform, note_id)
);

INSERT INTO notes_new (
  task_id, platform, note_id, source, title, content, content_truncated,
  content_type, transcript, url, author_hash, published_at, liked, collected,
  commented, content_hash, collected_at
)
SELECT
  task_id,
  CASE WHEN source = 'manual_import' THEN 'manual' ELSE 'xiaohongshu' END,
  note_id, source, title, content, content_truncated,
  'note', NULL, url, author_hash, published_at, liked, collected,
  commented, content_hash, collected_at
FROM notes;

CREATE TABLE comments_new (
  task_id      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  platform     TEXT NOT NULL DEFAULT 'xiaohongshu',
  comment_id   TEXT NOT NULL,
  note_id      TEXT NOT NULL,
  source       TEXT NOT NULL,
  content      TEXT NOT NULL,
  like_count   INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT,
  content_hash TEXT NOT NULL,
  is_noise     INTEGER NOT NULL DEFAULT 0 CHECK (is_noise IN (0,1)),
  collected_at TEXT NOT NULL,
  PRIMARY KEY (task_id, platform, comment_id),
  FOREIGN KEY (task_id, platform, note_id) REFERENCES notes_new(task_id, platform, note_id) ON DELETE CASCADE
);

INSERT INTO comments_new (
  task_id, platform, comment_id, note_id, source, content, like_count,
  created_at, content_hash, is_noise, collected_at
)
SELECT
  c.task_id,
  COALESCE(n.platform, CASE WHEN c.source = 'manual_import' THEN 'manual' ELSE 'xiaohongshu' END),
  c.comment_id, c.note_id, c.source, c.content, c.like_count,
  c.created_at, c.content_hash, c.is_noise, c.collected_at
FROM comments c
LEFT JOIN notes_new n ON n.task_id = c.task_id AND n.note_id = c.note_id;

DROP TABLE comments;
DROP TABLE notes;

ALTER TABLE notes_new RENAME TO notes;
ALTER TABLE comments_new RENAME TO comments;

CREATE INDEX idx_notes_task_hash ON notes(task_id, content_hash);
CREATE INDEX idx_notes_task_platform ON notes(task_id, platform);
CREATE INDEX idx_comments_task_note ON comments(task_id, note_id);
CREATE INDEX idx_comments_task_noise ON comments(task_id, is_noise);

ALTER TABLE source_attempts ADD COLUMN platform TEXT NOT NULL DEFAULT '';
UPDATE source_attempts
SET platform = CASE
  WHEN lower(source_id) LIKE '%bilibili%' OR lower(source_id) LIKE '%bili%' THEN 'bilibili'
  WHEN lower(source_id) LIKE '%weibo%' THEN 'weibo'
  WHEN lower(source_id) LIKE '%douyin%' THEN 'douyin'
  WHEN lower(source_id) LIKE '%zhihu%' THEN 'zhihu'
  WHEN lower(source_id) LIKE '%manual%' THEN 'manual'
  ELSE 'xiaohongshu'
END
WHERE platform = '';

ALTER TABLE tasks ADD COLUMN platform_stats_json TEXT NOT NULL DEFAULT '[]';

PRAGMA foreign_keys = ON;
