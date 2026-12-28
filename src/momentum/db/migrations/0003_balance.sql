-- 0003_balance: the Balance engine's own tables (targets and block preferences, quick-log entries, per-source consent).
-- Additive only: no existing table is touched, so there is no CHECK-constraint rebuild. Notification rows for the
-- balance nudge reuse the existing kind `review_prompt`, so `notifications.kind` is not changed either.
-- Relationship entries hold only a date, a duration and a short label the person chose: no names are needed.
CREATE TABLE balance_target(id INTEGER PRIMARY KEY,
  metric TEXT NOT NULL UNIQUE CHECK(metric IN('deep_work','outreach','exercise','sleep','quality_time','rest')),
  target INTEGER NOT NULL CHECK(target BETWEEN 0 AND 99),
  window_start TEXT NOT NULL CHECK(window_start GLOB '[0-2][0-9]:[0-5][0-9]'),
  window_end TEXT NOT NULL CHECK(window_end GLOB '[0-2][0-9]:[0-5][0-9]'),
  block_min INTEGER NOT NULL CHECK(block_min BETWEEN 15 AND 240),
  weekdays TEXT NOT NULL CHECK(length(weekdays)<=7 AND weekdays NOT GLOB '*[^0-6]*'),
  keywords TEXT NOT NULL DEFAULT '' CHECK(length(keywords)<=200),
  updated_utc INTEGER NOT NULL);
CREATE TABLE balance_log(id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN('relationship','exercise','sleep','deep_work','rest')),
  local_date TEXT NOT NULL CHECK(local_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  minutes INTEGER CHECK(minutes IS NULL OR minutes BETWEEN 1 AND 1440),
  label TEXT CHECK(label IS NULL OR length(label)<=40),
  created_utc INTEGER NOT NULL);
CREATE INDEX ix_balance_log_date ON balance_log(local_date, kind);
CREATE TABLE balance_consent(id INTEGER PRIMARY KEY,
  source TEXT NOT NULL UNIQUE CHECK(source IN('work','vitalis')),
  enabled INTEGER NOT NULL CHECK(enabled IN(0,1)),
  updated_utc INTEGER NOT NULL);
