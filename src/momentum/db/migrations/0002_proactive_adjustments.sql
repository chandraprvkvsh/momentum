-- 0002_proactive_adjustments (ADDENDUM-3 P12): proposals.origin gains 'adjustment'; proposals.kind gains
-- 'availability_change' and 'preference'. Nothing else changes: same columns, same index, same rows (ids kept).
--
-- SQLite cannot alter a CHECK constraint, so the table is rebuilt. The runner already holds a transaction, where
-- `PRAGMA foreign_keys=OFF` has no effect, so the rebuild is done with deferred foreign keys instead:
--   1. the rows are parked in a TEMP table (a plain copy, no references);
--   2. `proposals` is dropped and re-created under the same name with the wider CHECKs. Other tables keep their
--      REFERENCES proposals(id) and their gate triggers untouched, because the name never changes (no rename);
--   3. the rows are copied back with their ids. With `defer_foreign_keys=ON` the children are only checked at
--      COMMIT, when every parent row is back (the flag resets itself at COMMIT or ROLLBACK).
-- The whole script is one transaction: a failure leaves the version-1 database exactly as it was.
PRAGMA defer_foreign_keys=ON;
CREATE TEMP TABLE proposals_v1 AS SELECT * FROM proposals;
DROP TABLE proposals;
CREATE TABLE proposals(id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, capture_id INTEGER REFERENCES captures(id),
  origin TEXT NOT NULL CHECK(origin IN('capture','decompose','schedule','replan','review','energy','adjustment')),
  kind TEXT NOT NULL CHECK(kind IN('goal','project','task','reminder','time_block','context_update','capacity_change','defer','shrink','carry','drop','split','availability_change','preference')),
  payload_json TEXT NOT NULL, source_quote TEXT, span_start INTEGER, span_end INTEGER,
  target_id INTEGER, dedupe_of_task_id INTEGER REFERENCES tasks(id), conflicts_json TEXT,
  status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN('proposed','accepted','edited','rejected','expired')),
  llm_call_id INTEGER REFERENCES llm_calls(id), created_utc INTEGER NOT NULL, decided_utc INTEGER);
CREATE INDEX ix_prop_status ON proposals(status, created_utc);
INSERT INTO proposals(id, batch_id, capture_id, origin, kind, payload_json, source_quote, span_start, span_end,
  target_id, dedupe_of_task_id, conflicts_json, status, llm_call_id, created_utc, decided_utc)
  SELECT id, batch_id, capture_id, origin, kind, payload_json, source_quote, span_start, span_end,
  target_id, dedupe_of_task_id, conflicts_json, status, llm_call_id, created_utc, decided_utc FROM temp.proposals_v1;
DROP TABLE temp.proposals_v1;
