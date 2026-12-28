-- 0001_init: schema from docs/PLAN.md section 3.2 plus the confirm-gate triggers.
CREATE TABLE settings(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_utc INTEGER NOT NULL);
CREATE TABLE context_sections(id INTEGER PRIMARY KEY,
  section TEXT NOT NULL UNIQUE CHECK(section IN('identity','ambitions','values','constraints','routines','commitments','energy','other')),
  body TEXT NOT NULL CHECK(length(body)<=8000), version INTEGER NOT NULL DEFAULT 1, updated_utc INTEGER NOT NULL);
CREATE TABLE availability(id INTEGER PRIMARY KEY, weekday INTEGER NOT NULL CHECK(weekday BETWEEN 0 AND 6),
  start_local TEXT NOT NULL, end_local TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN('work','focus_high','focus_low','quiet','unavailable')), tz TEXT); -- NULL = current zone
CREATE TABLE captures(id INTEGER PRIMARY KEY, source TEXT NOT NULL CHECK(source IN('text','voice','review')),
  raw_text TEXT NOT NULL CHECK(length(raw_text) BETWEEN 1 AND 8000), is_paste INTEGER NOT NULL DEFAULT 0,
  tz TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN('new','parsing','proposed','done','failed')),
  error TEXT, created_utc INTEGER NOT NULL);
CREATE TABLE llm_calls(id INTEGER PRIMARY KEY, task TEXT NOT NULL, model TEXT NOT NULL, reasoning TEXT NOT NULL,
  prompt_tokens INTEGER, completion_tokens INTEGER, latency_ms INTEGER,
  outcome TEXT NOT NULL CHECK(outcome IN('ok','ok_after_retry','invalid','http_error','timeout')),
  error TEXT, created_utc INTEGER NOT NULL);
CREATE TABLE proposals(id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, capture_id INTEGER REFERENCES captures(id),
  origin TEXT NOT NULL CHECK(origin IN('capture','decompose','schedule','replan','review','energy')),
  kind TEXT NOT NULL CHECK(kind IN('goal','project','task','reminder','time_block','context_update','capacity_change','defer','shrink','carry','drop','split')),
  payload_json TEXT NOT NULL, source_quote TEXT, span_start INTEGER, span_end INTEGER,
  target_id INTEGER, dedupe_of_task_id INTEGER REFERENCES tasks(id), conflicts_json TEXT,
  status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN('proposed','accepted','edited','rejected','expired')),
  llm_call_id INTEGER REFERENCES llm_calls(id), created_utc INTEGER NOT NULL, decided_utc INTEGER);
CREATE INDEX ix_prop_status ON proposals(status, created_utc);
CREATE TABLE goals(id INTEGER PRIMARY KEY, statement TEXT NOT NULL CHECK(length(statement)<=300), why TEXT,
  target_date TEXT, review_cadence TEXT NOT NULL DEFAULT 'weekly' CHECK(review_cadence IN('weekly','monthly','quarterly')),
  woop_json TEXT, status TEXT NOT NULL DEFAULT 'active' CHECK(status IN('active','paused','done','dropped')),
  origin_proposal_id INTEGER REFERENCES proposals(id), created_utc INTEGER NOT NULL, updated_utc INTEGER NOT NULL);
CREATE TABLE projects(id INTEGER PRIMARY KEY, goal_id INTEGER REFERENCES goals(id) ON DELETE SET NULL,
  title TEXT NOT NULL, outcome TEXT, done_definition TEXT,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN('active','paused','done','dropped')),
  origin_proposal_id INTEGER REFERENCES proposals(id), created_utc INTEGER NOT NULL, updated_utc INTEGER NOT NULL);
CREATE TABLE recurrences(id INTEGER PRIMARY KEY, rrule TEXT NOT NULL, dtstart_local TEXT NOT NULL, tz TEXT,
  time_mode TEXT NOT NULL CHECK(time_mode IN('floating','fixed_zone')), created_utc INTEGER NOT NULL);
CREATE TABLE tasks(id INTEGER PRIMARY KEY, project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
  title TEXT NOT NULL CHECK(length(title)<=200), next_action TEXT NOT NULL, mvv TEXT, if_then TEXT,
  estimate_min INTEGER CHECK(estimate_min BETWEEN 5 AND 480), energy TEXT CHECK(energy IN('low','medium','high')),
  priority INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 1 AND 3),
  due_date TEXT, due_time TEXT, due_tz TEXT, time_mode TEXT NOT NULL DEFAULT 'floating',
  recurrence_id INTEGER REFERENCES recurrences(id),
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN('active','done','dropped','someday')),
  actual_min INTEGER, completed_utc INTEGER, origin_proposal_id INTEGER REFERENCES proposals(id),
  created_utc INTEGER NOT NULL, updated_utc INTEGER NOT NULL,
  CHECK(due_time IS NULL OR due_date IS NOT NULL));
CREATE INDEX ix_tasks_status_due ON tasks(status, due_date);
CREATE TABLE task_deps(task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  depends_on_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  PRIMARY KEY(task_id, depends_on_id), CHECK(task_id<>depends_on_id));
CREATE TABLE time_blocks(id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
  title TEXT NOT NULL, start_local TEXT NOT NULL, end_local TEXT NOT NULL, tz TEXT NOT NULL,
  time_mode TEXT NOT NULL DEFAULT 'floating', start_utc INTEGER NOT NULL, end_utc INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN('task','fixed','buffer','break')), pinned INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK(status IN('committed','done','slipped','cancelled')),
  recurrence_id INTEGER REFERENCES recurrences(id), occurrence_date TEXT,
  origin_proposal_id INTEGER REFERENCES proposals(id), created_utc INTEGER NOT NULL, updated_utc INTEGER NOT NULL,
  CHECK(end_utc>start_utc), UNIQUE(recurrence_id, occurrence_date));
CREATE INDEX ix_blocks_time ON time_blocks(status, start_utc);
CREATE TABLE reminders(id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
  block_id INTEGER REFERENCES time_blocks(id) ON DELETE CASCADE, title TEXT NOT NULL,
  fire_local TEXT, tz TEXT, time_mode TEXT NOT NULL DEFAULT 'floating', recurrence_id INTEGER REFERENCES recurrences(id),
  class TEXT NOT NULL CHECK(class IN('explicit','soft')), active INTEGER NOT NULL DEFAULT 1,
  origin_proposal_id INTEGER REFERENCES proposals(id), created_utc INTEGER NOT NULL,
  CHECK(fire_local IS NOT NULL OR recurrence_id IS NOT NULL));
CREATE TABLE reminder_instances(id INTEGER PRIMARY KEY, reminder_id INTEGER NOT NULL REFERENCES reminders(id) ON DELETE CASCADE,
  occurrence_key TEXT NOT NULL, due_local TEXT NOT NULL, tz TEXT NOT NULL, due_utc INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN('pending','claimed','delivered','acknowledged','snoozed','missed','digested','cancelled')),
  snooze_count INTEGER NOT NULL DEFAULT 0, dst_adjusted INTEGER NOT NULL DEFAULT 0,
  claimed_utc INTEGER, delivered_utc INTEGER, ack_utc INTEGER, late_by_s INTEGER,
  UNIQUE(reminder_id, occurrence_key));
CREATE INDEX ix_ri_due ON reminder_instances(status, due_utc);
CREATE TABLE notifications(id INTEGER PRIMARY KEY, instance_id INTEGER REFERENCES reminder_instances(id) ON DELETE SET NULL,
  kind TEXT NOT NULL CHECK(kind IN('reminder','digest','daily_plan','review_prompt','system')),
  soft INTEGER NOT NULL, local_date TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
  channel TEXT NOT NULL CHECK(channel IN('desktop','capture','ntfy','inbox_only')),
  delivered_ok INTEGER NOT NULL, dnd_active INTEGER, error TEXT, created_utc INTEGER NOT NULL, read_utc INTEGER);
CREATE INDEX ix_notif_unread ON notifications(read_utc, created_utc);
CREATE INDEX ix_notif_budget ON notifications(local_date, soft);
CREATE TABLE capacity_overrides(id INTEGER PRIMARY KEY, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
  cap_factor REAL NOT NULL CHECK(cap_factor BETWEEN 0.2 AND 1.0), reason TEXT,
  origin_proposal_id INTEGER REFERENCES proposals(id), CHECK(end_date>=start_date));
CREATE TABLE reviews(id INTEGER PRIMARY KEY, type TEXT NOT NULL CHECK(type IN('daily','weekly')),
  period_start TEXT NOT NULL, period_end TEXT NOT NULL, facts_json TEXT NOT NULL, reflection TEXT, summary TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN('open','done','skipped')),
  created_utc INTEGER NOT NULL, done_utc INTEGER, UNIQUE(type, period_start));
CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  event TEXT NOT NULL CHECK(event IN('created','done','slipped','rescheduled','shrunk','deferred','dropped','snoozed','carried')),
  detail_json TEXT, actor TEXT NOT NULL CHECK(actor IN('user','system')), created_utc INTEGER NOT NULL);
CREATE INDEX ix_events ON task_events(event, created_utc);
CREATE TABLE audit_log(id INTEGER PRIMARY KEY, table_name TEXT NOT NULL, row_id INTEGER NOT NULL,
  action TEXT NOT NULL CHECK(action IN('insert','update','delete')),
  actor TEXT NOT NULL CHECK(actor IN('user','system','user_confirmed_proposal')),
  proposal_id INTEGER REFERENCES proposals(id), diff_json TEXT, created_utc INTEGER NOT NULL);

-- Confirm gate (PLAN 3.2): no row may claim a proposal that was not accepted or edited.
CREATE TRIGGER trg_goals_confirm_gate BEFORE INSERT ON goals
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;
CREATE TRIGGER trg_projects_confirm_gate BEFORE INSERT ON projects
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;
CREATE TRIGGER trg_tasks_confirm_gate BEFORE INSERT ON tasks
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;
CREATE TRIGGER trg_time_blocks_confirm_gate BEFORE INSERT ON time_blocks
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;
CREATE TRIGGER trg_reminders_confirm_gate BEFORE INSERT ON reminders
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;
CREATE TRIGGER trg_capacity_overrides_confirm_gate BEFORE INSERT ON capacity_overrides
WHEN NEW.origin_proposal_id IS NOT NULL AND
 (SELECT status FROM proposals WHERE id=NEW.origin_proposal_id) NOT IN ('accepted','edited')
BEGIN SELECT RAISE(ABORT,'unconfirmed proposal'); END;

-- Provenance is write-once: origin_proposal_id cannot be backfilled, changed or cleared.
CREATE TRIGGER trg_goals_origin_immutable BEFORE UPDATE OF origin_proposal_id ON goals
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
CREATE TRIGGER trg_projects_origin_immutable BEFORE UPDATE OF origin_proposal_id ON projects
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
CREATE TRIGGER trg_tasks_origin_immutable BEFORE UPDATE OF origin_proposal_id ON tasks
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
CREATE TRIGGER trg_time_blocks_origin_immutable BEFORE UPDATE OF origin_proposal_id ON time_blocks
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
CREATE TRIGGER trg_reminders_origin_immutable BEFORE UPDATE OF origin_proposal_id ON reminders
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
CREATE TRIGGER trg_capacity_overrides_origin_immutable BEFORE UPDATE OF origin_proposal_id ON capacity_overrides
WHEN NEW.origin_proposal_id IS NOT OLD.origin_proposal_id
BEGIN SELECT RAISE(ABORT,'origin_proposal_id is immutable'); END;
