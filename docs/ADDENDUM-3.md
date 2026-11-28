# Addendum 3: Momentum, the planning and execution assistant (2026-11-28)

Scope: gap analysis of the existing build (PLAN.md, ADDENDUM-1, ADDENDUM-2, code through P7) against the new product requirement, and the phases that close the gaps. These decisions override PLAN.md, ADDENDUM-1 and ADDENDUM-2 where they differ. Docs only: nothing here is implemented, tested or committed.

## 1. The requirement, restated

Momentum keeps a complete picture of the person's goals, projects, tasks, priorities, habits, deadlines, preferences and schedule, and uses it all the time to: decide what matters, plan the day, break goals into actions, prioritise, track progress, find bottlenecks and adapt the schedule as things change. The person should not have to plan everything by hand. It is not a to-do list.

Unchanged principles (they are the product, not obstacles to it):
- The model extracts, phrases and proposes. Code computes every number, date, score and placement.
- Nothing committed changes without an accepted proposal (DB trigger plus service check, PLAN section 3.2).
- Restraint rules hold: additions-only schedule diffs, no silent moves, nudge budget (6 soft per day), quiet hours, snooze ceiling, banned-copy lint, crisis gate before any model call.

"Without planning everything manually" is met by Momentum **preparing** the plan and the changes, ready to accept in one action. It is not met by changing things on its own.

## 2. Gap analysis

| Capability | Status | Where it lives now | Gap |
|---|---|---|---|
| Decide what matters | Partly | `planner/replan.daily_plan` (groups: block, carried, due today, earlier, tomorrow; sorted by group, priority, due); `services/plan.today_view` plus optional `rank_today` (top 3, reason <= 140 chars); `skills/prioritisation` | Today calls `today_view(llm=None)` (`web/routes/today.py`), so the UI always uses the fallback sort. Goals, dependencies ("blocks N") and cost of waiting do not affect the order. There are no visible reasons for an item's position. Tasks with no due date never appear unless carried. |
| Plan the day | Partly | `services/plan.propose_schedule` (7-day greedy placement, additions only, unplaced with reasons); `morning_menu` (sweep plus slipped menu); `daily_plan` load against cap | No "plan my day" action that turns today's chosen items into today's blocks in one proposal batch. The `daily_plan` notification kind exists in the schema, but no daemon code sends it. |
| Break goals into actions | Covered (first step) | `services/plan.decompose_goal`, T3 (up to 3 projects x 3 next actions, suggested badge, per-item accept) | Decomposition runs once. When a project's last next action is done, nothing proposes the next one, so projects stall without anyone noticing. |
| Prioritise | Partly | `tasks.priority` 1-3; sort in `daily_plan` and `placement._order` (dependency order, due, priority, created); `capacity.demand_vs_capacity`; `rank_today` | There is no goal weighting or deadline-pressure measure, and no rule that work which unblocks other work goes first. Two goals competing for the same hours are shown numerically only in scenario 8, not in a view. |
| Track progress | Partly | `services/reviews._facts` (done, planned, slipped, carried, habits x of y, goals touched and untouched, estimate ratio) | Facts are weekly totals. There is no per-goal or per-project view (done vs remaining, last touched, next action, demand vs time left before the target date). |
| Identify bottlenecks | Missing (inputs exist) | `replan.slip_count`, `reviews` est_ratio, `conflicts.detect_dependency_inversions/cycles`, `placement` unplaced reasons, `goals_untouched` | Nothing combines these signals into named bottlenecks with evidence. |
| Adapt the schedule | Partly | T7 replan (slipped to carry, shrink, defer, split, drop; drop gated); `plan.propose_interruption`; energy signal to `capacity_change`; `propose_reschedule` | All reactive: it runs only on the morning menu, a user interruption or a review. Nothing notices that a new commitment, an over-cap day or a slip has made a due date infeasible, and then prepares a fix. |
| Continuous use of context | Partly | `context_sections` (8 sections) packed into parse_capture, decompose and context_intake; availability, quiet hours, cap, overrides, buffer used by the planner | Free-text preferences ("no calls before 10", "gym Mon/Wed/Fri") do not reach the planner unless typed into availability by hand. Context is never checked for staleness. Ranking ignores goals and context. |
| Habits | Partly | Recurring reminders, the habits-and-routines skill, "5 of 7" facts | No habit entity: a habit is a recurring reminder. That is enough for v1 (see decision D7). |
| Schedule from outside (calendar) | Missing (known limit, PLAN section 10) | none | Fixed commitments live only in Momentum. See P13 (optional). |

## 3. Design decisions

**D1. Focus score (code), reasons (codes), phrasing (optional model).** New module `planner/focus.py`. It computes a score for each active task and attaches reason codes. Each code is a fact; the reason shown is built from the codes. The model never ranks without code-provided candidates and reasons.

| Reason code | Fact (code-computed) | Weight (design choice, UNVERIFIED as evidence; tunable in Settings) |
|---|---|---|
| `due_soon` | due within 0-2 local days | 40 (today), 30 (tomorrow), 20 (in 2 days) |
| `infeasible_soon` | `detect_insufficient_time` says it no longer fits before its due date | 35 |
| `unblocks` | N active tasks depend on it | 10 x N, max 30 |
| `goal_link` | belongs to an active goal | 10; plus 10 if that goal is untouched >= 14 days |
| `carried` | carried or slipped >= 2 times | 10 (and it becomes a shrink candidate, not a louder one) |
| `priority` | user priority 1/2/3 | 20 / 10 / 0 |
| `waiting_on_prereq` | an unfinished dependency exists | excluded from today's focus list |
| `pinned` | committed block today | always shown first, not scored |

Ties break by due date, then created. The top 3 (fewer if the load cap is reached) form the "What matters today" list. `rank_today` stays optional and may only **reorder** within the code's top 5, giving one reason that must cite one of the reason codes present. Otherwise the code's order and the template reason are shown.

**D2. "What matters today" view.** It replaces the Today top-3 block. Each item shows a title, one-line reason chips from D1 ("due tomorrow", "unblocks 2", "goal untouched 3 weeks"), the estimate x buffer, and actions [Plan it] [Shrink] [Not today]. "Not today" is a user action (task_event `deferred`, no model). Opening the page never calls the model (the current rule stays). Phrasing is fetched only on an explicit "Explain" click.

**D3. Plan my day = one proposal batch.** A button (and an optional morning `daily_plan` soft notification, counted in the nudge budget, off by default) runs `placement.place` for today only, over the D2 list plus items due today. The output is a `schedule` batch: additions only, unplaced items with reasons, and a load bar. Accept-all is allowed (no paste, no model text) unless there is a conflict. The user can change the day with [Not today] and re-run.

**D4. Goal progress (code).** New `services/progress.py`. For each active goal: projects, tasks done/active/someday, last activity date, the next action of each project (or "none"), demand vs capacity to the target date (`demand_vs_capacity`), habit counts. Shown on Goals & Projects as plain facts. No percentages that imply precision, no colours for "bad", banned-copy lint on templates.

**D5. Bottleneck detector (code), phrased by the model (optional).** New `planner/bottlenecks.py`, pure functions over the DB, run on the Review page and by D6. Each detector returns `{code, subject_ids, evidence{...numbers...}}`. Thresholds are design choices (UNVERIFIED), stored in settings.

| Code | Rule | Suggested proposal (closed menu) |
|---|---|---|
| `repeat_slip` | a task slipped >= 3 times in 14 days | shrink (mvv) or split; drop only if the user marks it unwanted (existing gate) |
| `estimate_drift` | median actual/estimate >= 1.5 over the last 10 completions in one project or energy band | raise that group's buffer (a `capacity_change`-like settings proposal), shown with the numbers |
| `blocked_chain` | a task blocks >= 2 others and has not moved in 7 days, or has an unmet dependency on someone else ("waiting on" in its title or quote) | put it in today's focus list; or add a "chase" next action |
| `dependency_cycle` / `inversion` | existing `conflicts` detectors | fix dependency (edit), no model |
| `overloaded_days` | >= 3 of the next 7 days planned over the cap, or a week's demand over capacity | defer the lowest-scored items (D1) to the first days with room; or a `capacity_change` |
| `stalled_project` | an active project with no active next action | "Add the next step" (opens decompose for that project, one project, max 3 actions) |
| `untouched_goal` | an active goal with no task activity in >= 21 days | keep / pause goal / plan one small action |
| `deadline_risk` | a goal's or task's demand to its target date exceeds capacity | extend the date / shrink scope / reduce another commitment (prioritisation skill's three choices) |

The model task T10 `explain_bottlenecks` (<= 500 output tokens, reasoning none) gets only the detector outputs (codes, ids, counts, titles inside the data tags) and returns `{"items":[{"code","text<=200"}]}`. Validators: codes and ids subset of input; every number in `text` present in the evidence; banned-copy lint; crisis/flag keys as ADDENDUM-2 #1/#2. Fallback: one fixed template per code. Copy uses neutral words only ("moved 3 times", "no step planned"); "behind", "overdue", "failed" stay banned.

**D6. Proactive replan proposals (code-triggered, never applied).** New `services/adapt.py`, run (a) by the web process after any accepted proposal or a done/slip event, and (b) once a day by the first Today load (same pattern as `plan.sweep`). The daemon still never calls the model. Triggers:
1. A new accepted block makes a day exceed the cap, or overlaps a soft-scheduled task block.
2. A slip makes a due date infeasible (`detect_insufficient_time`).
3. An `overloaded_days` or `deadline_risk` bottleneck appears that was not there yesterday.

Output: at most **one** "Suggested adjustments" bundle per local day, holding at most 3 proposals (defer, shrink, carry, split, time_block replacements, `capacity_change`), checked for feasibility by `place`. It is shown as an inbox card. A desktop notification only if the user turns it on, and then as a soft notification inside the nudge budget and quiet hours. Ignored bundles expire after 24 h (proposal status `expired`) and the same trigger does not re-fire for the same subject for 72 h. A new `adjustment` origin value is added to `proposals.origin` (migration 0002). The restraint snapshot test extends to `adapt.py`: zero changes to committed rows without accept.

**D7. Habits stay recurring reminders in v1.** A habit view lists recurring task/reminder pairs with "x of y this week" facts (already computed). No streaks. A habit with 3 consecutive weeks under half done becomes a `repeat_slip`-style "make it smaller?" suggestion, phrased neutrally.

**D8. Context into structure.** `context_intake` (T9) gains two proposal kinds, both through the confirm gate: `availability_change` (weekday, start, end, kind from the closed availability set) and `preference` (closed keys: `no_tasks_before`, `no_tasks_after`, `max_focus_block_min`, `preferred_focus_part_of_day`, `meeting_free_days`). Values are traced to the quote (numbers and weekday words must appear). The planner reads accepted preferences as constraints. A weekly review fact `context_last_updated_days` triggers one neutral prompt ("Your context was last updated 9 weeks ago. Still accurate?") when over 60 days. That prompt counts in the nudge budget.

**D9. Optional calendar input (read-only, local).** Import a local `.ics` file (no network, no OAuth) into fixed blocks with `kind='fixed'` and `origin_proposal_id` from an `import` proposal batch the user accepts. RRULE expansion reuses `timeutil`. No write-back. This is optional and scheduled last (P13).

**D10. Naming.** The package, CLI and import path are all `momentum` (trademark and PyPI availability UNVERIFIED).

## 4. Phases (after P8; each tests first, `scripts/test.sh`)

**P9. Focus score and "What matters today".** Files: `planner/focus.py`, `services/plan.today_view` (uses focus), Today template, settings keys for weights.
- Tests first: unit tests per reason code; a property test (hypothesis) that tasks with an unmet dependency never appear, that pinned blocks are always first, and that the list never exceeds 3 or the remaining cap; `rank_today` may only reorder within the code's top 5 (invalid IDs or reasons without a code fall back); the page load makes 0 model calls (fake LLM request count = 0).
- Accept: `scripts/test.sh tests/unit/planner/test_focus.py tests/web` passes; new scenarios s36 (dependency first: the prerequisite ranks above its dependent), s37 (untouched goal surfaces one small action), s38 (no-due-date task with goal link appears) pass in fake mode.

**P10. Plan my day and goal progress.** Files: `services/plan.plan_today`, `services/progress.py`, Goals page facts, optional `daily_plan` notification in the daemon (soft, budgeted, default off).
- Tests first: the batch is additions only, never over the cap, never in quiet hours; accept-all is refused when there is a conflict; progress facts are exact on fixtures; the daemon sends at most one `daily_plan` per local day, inside the budget; the restraint snapshot is unchanged.
- Accept: integration and daemon suites pass; scenario s39 ("plan my day" with 2 fixed meetings and 5 tasks: blocks avoid the meetings, the rest are unplaced with reasons).

**P11. Bottleneck detector and T10.** Files: `planner/bottlenecks.py`, `prompts/explain_bottlenecks.md`, `llm/tasks.explain_bottlenecks`, schema, validators, Review page section.
- Tests first: one positive and one near-miss fixture per detector code; numbers in model text must be in the evidence; banned-copy lint; fallback templates; the injection suite gains 5 cases with attack text in task titles that feed the detector (`flag` set, no new item); the crisis title rule from ADDENDUM-2 #1.
- Accept: `scripts/test.sh tests/unit/planner/test_bottlenecks.py tests/unit/llm tests/injection` passes; scenario s20 (week of slippage) now also expects `repeat_slip` and `estimate_drift` with exact evidence.

**P12. Proactive adjustments.** Files: `services/adapt.py`, migration `0002` (`proposals.origin` adds `adjustment`; `kind` adds `availability_change`, `preference`), inbox card.
- Tests first: each trigger produces at most one bundle per day of at most 3 proposals; 72 h cool-down per subject; expiry after 24 h; zero committed-row changes without accept (snapshot); soft notification only when enabled, within budget and quiet hours; migration on the previous fixture database.
- Accept: scenarios s40 (new meeting pushes Tuesday over the cap: one bundle proposing a defer, nothing moved before accept), s41 (slip makes a due date infeasible: shrink or split proposed), s42 (seven days of over-cap: one bundle per day max, not seven cards) pass; hard invariants of PLAN section 8 hold in the soak test with adaptation on.

**P13. Context into structure, habits view, optional ICS import.** Files: `context_intake` schema and prompt changes (two new kinds), `planner/placement` reading preferences, habits view, `services/ics_import.py` (optional).
- Tests first: preference values trace to the quote; the planner honours `no_tasks_before` in a property test; the staleness prompt fires once per 60 days; ICS import of DST-crossing recurring events matches `tests/time` expectations; import creates nothing before accept.
- Accept: the prompt red-team harness (ADDENDUM-2 #12) re-run for context_intake and explain_bottlenecks, with before and after pass rates reported; scenario s43 ("I never take calls before 10, gym Mon/Wed/Fri 7-8am") yields one preference and three availability proposals.

**P14. Release gate additions.** The live run adds T10 and the changed T9 to the 10-scenario stability set. A reviewer scores transcripts with the rubric (Restraint 0 fails). New hard invariant: proactive bundles <= 1 per local day; silent moves = 0.

## 5. What is deliberately not done
- No autonomous rescheduling, ever. No learned ranking model. No streaks or scores shown as judgements.
- No cloud calendar sync or write-back in v1.
- No "AI decides what matters": the code ranks by stated facts, and the person decides.

## 6. Impact on build order
1. Finish P8 as planned (scenarios, live, soak, real browser and mic). Nothing here blocks it.
2. P9, then P10 (P10 uses the focus list). One phase at a time, in sequence.
3. P11 can start in parallel with P10 (it reads the DB only and adds one prompt).
4. P12 after P10 and P11 (it uses focus scores and bottleneck codes); it carries the only migration (0002).
5. P13 after P12 (it uses the 0002 kinds). ICS import is optional and can slip past the first public release.
6. P14 last, folded into the existing section 10 Definition of Done; the README gains a "How Momentum decides" section that lists the reason codes and states that nothing changes without the user's accept.

## 7. P12 as built (2026-11-28): where it differs from the text above

Implemented and tested; not committed. The text above stays the design; this section records what was actually built.

- **Who runs it.** The daemon (`daemon/proactive_tick.py`, called at the end of each tick) creates the bundle and sends the optional notices, through `services/proactive.py` (new; the file is not called `adapt.py`). D6 said the web process would run it; the daemon-only version needs no page load and no event hook. The daemon still has no model and applies nothing: it writes `proposals` (origin `adjustment`), flips its own unanswered ones to `expired`, writes `notifications` and `settings.daemon_*`. The web process only shows the open bundle on Today.
- **Triggers.** `deadline_risk` (shrink the largest item) and `overloaded_days` (defer the lowest focus score to the first day with room). The slip and "new accepted block" triggers of D6 are covered because both end up as one of those two bottlenecks on the next check (at most every 15 minutes). `estimate_drift`, `repeat_slip` and the others are not turned into proactive bundles (they stay on the Review page as clicks).
- **Guards.** One bundle per local day (DST days of 23 or 25 hours are still one day); no new bundle while an earlier one is open; at most 3 proposals; 24 h expiry; 72 h cool-down per detector key (even after a reject); nothing is made in quiet hours; mode `off` makes nothing.
- **Notification.** Off by default. Mode `notify` sends ONE soft notification (`notifications.kind='review_prompt'`, no new notification kind) inside the nudge budget, outside quiet hours, not under Do Not Disturb (DND holds it back; reminders still ignore DND as before), and not within 72 h of a crisis-held capture (`captures.error='safety_hold'`). Clicking it opens `/#adjustments` on Today (the freedesktop `default` action; opens `http://127.0.0.1:8765` by default).
- **Daily plan.** The `daily_plan` notification kind is now sent by the daemon, opt-in (`settings.daily_plan_notify`), once per local day, only when something is planned, with the same limits. Copy is fixed templates in `daemon/copy.py` (`PROACTIVE_TEMPLATES`, `lint_strict`: the shame words plus streaks, scores, rankings).
- **Migration 0002.** `proposals.origin` gains `adjustment`; `kind` gains `availability_change` and `preference` (nothing creates those two yet; P13). Rebuilt with deferred foreign keys inside the runner's transaction; rows keep their ids. Forward-only: an older build refuses the database.
- **Known limits.** A crisis hold from the voice route leaves no capture row, so it does not silence the notice (the web route and typed captures do). The click opens port 8765 even when `momentum serve --port` is different. Scenario files s40 to s42 are not added (this phase may not edit `scenarios/`); the same cases are integration tests in `tests/integration/test_svc_proactive.py`.

## 8. P13 as built (2026-11-28): where it differs from the text above

Implemented and tested; not committed. D7, D8 and D9 stay the design; this records what was built.

- **No new migration.** Migration 0002 already had the `availability_change` and `preference` kinds. Preferences are written to `settings` (`planning_preferences` for the two time limits, the existing `buffer_default` for the buffer) and availability rows to `availability`; imported events are `time_blocks` with `kind='fixed'`. The import identity (UID hash plus occurrence) lives in one `settings` key, `calendar_index`, because `time_blocks` has no UID column.
- **Structured context is code, not T9.** This phase leaves `llm/` and `prompts/` unchanged, so `context_intake` is unchanged. `planner/structure.py` is a closed English grammar (time limits, a buffer, labelled windows on named days, protected days, no-meeting blocks, energy by part of day). `services/context.propose_structure` runs it on an explicit click ("Find scheduling preferences in my notes"), over the saved sections, and writes proposals with origin `review`: s43 ("I never take calls before 10, gym Mon/Wed/Fri 7-8am") gives one preference and three availability proposals. Each keeps its exact quote and the literal tokens it relied on (`stated`); `structure.traces` checks that values follow from them, and `proposals.accept` checks again, plus that the quote is still in the note. Ambiguous clock times ("1-2", "never before 4") are left alone; "before N" with no am/pm means am for N from 5 to 12, "after N" means pm for N from 1 to 11 (shown on the card; reject if wrong). Energy and part-of-day windows use the owner's own part-of-day settings. A suggestion decided in the last 14 days, already applied, or already open is not made again; at most 12 per run.
- **How the planner uses them.** `planner/preferences.apply` turns `no_tasks_before/after` into `unavailable` windows per weekday inside `replan.context_from_conn`, so placement, the focus list and every reader of `ctx.availability` honour them. They are skipped when the grid has no work or focus window (a limit with no known free time would leave nothing to plan in). Garbage stored values are ignored.
- **Habits** (`services/habits.py`, `/habits`): a habit is an active reminder with a recurrence. Counts are "done of planned this week" and last week (planned comes from expanding the rule in the owner's zone, so DST weeks still plan 7 days). No streak, score or percentage; copy goes through the strict lint. When the last 2 full days were not marked done, a button offers "Make it smaller": one `shrink` proposal (origin `review`), only on that click, one open at a time, one per local day, 72 h per habit even after a reject, none for 72 h after a crisis-held capture. It does not use the daily adjustment bundle (different origin) and sends no notification.
- **Calendar import** (`planner/ics.py`, `services/calendar_import.py`, `/calendar`): own small parser, no new dependency (an `icalendar` dependency would add a second RRULE engine and no hostile-input caps; `dateutil` is already a dependency and also reads VTIMEZONE). Read-only, local bytes only. Handles RRULE (daily to yearly; sub-daily refused), EXDATE, RECURRENCE-ID overrides, all-day, floating, UTC, TZID (IANA, path style, X-LIC-LOCATION, the file's own VTIMEZONE rules, a few Windows names; an unknown zone skips the event), STATUS:CANCELLED, TRANSP:TRANSPARENT (skipped). A preview (proposals, origin `schedule`, hidden from the Capture list) then Accept or Discard; accept is the confirm gate. Re-import: same UID and occurrence and same content makes nothing; changed content becomes an update of the same block; a cancelled event, or an occurrence the file no longer has while the series is still there, becomes a cancel; a block the owner removed is not brought back; events absent from the file are left alone. Titles are labels (<= 80 characters, no angle brackets, instruction-like titles replaced by "Imported event" and flagged); descriptions and every other property are dropped unread and nothing is fetched. Caps: 1 MiB file (and the upload body is cut off before it is parsed, by `web/bodycap.py`), 1,000 events, 400 blocks in the 8-week window (a file over it is refused whole), 120 per event, 31 days long, years 1970 to 2100, nesting 6, lines 20,000 of 4,096 characters, index 4,000 (entries for blocks that ended over 30 days ago are forgotten).
- **Edits outside the planned list, each forced:** `services/proposals.py` (two writer entries and a 4-line branch in `_w_time_block`, because writers are a private table there), `planner/replan.py` (the one call in `context_from_conn`), `db/` untouched. The ADDENDUM-3 staleness prompt ("context last updated N weeks ago") and the red-team harness re-run (P13 accept lines) are not part of this task and were not done.
