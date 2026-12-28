"""Services layer (PLAN phase P5): everything deterministic around the LLM.

The model only extracts and proposes. These modules store captures, turn validated drafts into `proposals`, and
write real rows only when a proposal is accepted (`proposals.accept`). Every write runs inside one
`BEGIN IMMEDIATE` transaction (`db.connection.write_tx`), carries `origin_proposal_id`, and leaves an `audit_log`
row. Nothing here commits, moves or deletes a user's commitment on its own.

Modules: capture (capture -> proposals, chips), proposals (accept/reject/accept-all/expiry and the row writers),
plan (schedule proposals, today/week views, morning menu, interruptions, decompose), tasks_ops (done, snooze,
reschedule, option proposals), reviews (daily/weekly facts and review), context (standing context, settings,
availability, context intake) and export (JSON round trip and Markdown).
"""
