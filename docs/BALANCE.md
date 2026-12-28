# Balance

A weekly, fact-based view across four areas: startup, body, relationship and rest. It lives at `/balance` (and as
read-only JSON at `/api/balance`). It shows plain counts against targets you set. It never shows a score, a grade or a
streak, makes no medical claims and gives no diagnosis. It only ever proposes; nothing is booked without your confirm click.

## What it shows

The week runs Monday to Sunday in your local time zone (DST-correct). "Days left" counts today, so on a Friday it says 3.

| Area | Measure | Where the count comes from |
| --- | --- | --- |
| Startup | Deep work blocks | done blocks whose title matches your keywords, plus quick-log entries |
| Startup | Outreach sent | work summary only (needs consent); otherwise "unavailable: ..." |
| Body | Exercise sessions | quick log, done blocks, and (with consent) vitalis; counted by distinct day |
| Body | Sleep nights at your target | quick log and (with consent) vitalis; the target is your own number of hours |
| Relationship | Relationship time | quick log and done blocks; counted by distinct day |
| Rest | Rest blocks | done blocks and quick-log entries |

**Calendar events and protected blocks count too.** A committed event or protected block (kind `fixed`, for example an
imported calendar event or a block you confirmed from a suggestion) whose title contains one of a target's keywords
counts toward that metric once its time has passed, and shows as "planned" before. Only the title (to match the words)
and the time are read; nothing from the event is shown or copied. You choose the words per target under "Targets and
preferred times", so tagging an event is just putting the word in its title. An event counts when its time has passed
whether or not you went: use the quick log or delete the event if that is not what happened.

A row reads like "Relationship time: 1 of 2, 1 more planned, 3 days left". Blocks that are planned but not yet done are
shown as "planned" and never counted as done. A target of 0 hides a measure. If no source can answer, the row says
"unavailable: <reason>" instead of a number; if one of two sources fails the count is shown with "partial: ...".

Other parts of the page:

- **Weekly summary**: one calm paragraph of counts, what is reached, what is still open, what is unavailable.
- **A gentle heads-up** (at most one): shown only when three or more signals stack up: exercise at 0 with nothing planned
  late in the week (Friday on); relationship time at 0 with nothing planned; sleep nights at target at 0 after at least
  two logged nights, late in the week; a deadline within 7 days (a top-priority task due soon, or an application deadline
  from the work summary). It lists the counts, says nothing about you, and offers one small option. Unavailable rows never
  raise a signal, and "no data" is never read as "short sleep".
- **Protected blocks you could make**: free slots inside the windows and weekdays you set, never in the past, never over a
  busy block (10 minutes kept clear), never in quiet hours, at most two per area and four in all. Confirm creates one
  ordinary `time_block` proposal and sends you to the Plan page; it becomes a block (kind `fixed`, pinned, so the planner
  keeps the time free) only when you accept it there. A forged or stale confirm key creates nothing.
- **Quick log**, **targets and preferred times**, **optional sources** (consent switches).
- **Late-night work line** (off by default): a switch under "Targets and preferred times". When on, the page (and the
  JSON) shows one fact line such as "2 work blocks ended after 22:00 this week." It counts task blocks and events titled
  with the deep-work words that have already ended and ended after 22:00 on your local clock (a block that runs past
  midnight counts). It is a count, with no target, no warning and no advice, and it never affects the early warning.

## Privacy model

- Everything lives in momentum's own SQLite database (migration `0003_balance.sql`: `balance_target`, `balance_log`,
  `balance_consent`). Nothing is sent anywhere. The Balance code never calls a model and no Balance text is put in a
  prompt. Notices use fixed words with no numbers and no details.
- A relationship entry is a date, a duration and a short label you pick (presets such as "Date night", or your own up to
  40 characters; no names are needed or asked for). Angle brackets are stripped and the label is escaped when shown. A
  label that trips the crisis-wording detector is not saved and the fixed supportive page is shown instead.
- The JSON endpoint returns counts, sentences and suggestions only: no log entries, labels, file paths or tokens.
- Export, import and "forget everything" cover the three new tables (a forget erases your log, targets and consent).
- Planner-local data (time blocks and tasks) is read by keyword in titles, only to count. Block titles are never copied
  into any Balance output.

## How consent works

Both outside sources are **off by default**. Each has its own switch on the Balance page; with a switch off, the source is
not opened or contacted at all, and the page says "off". Locations are stored (never a token value):

- **Work summary** (`GET /api/summary`, bearer token, contract `summary_v1`): the address must be a local one
  (`http://127.0.0.1:PORT` or `localhost`); the token is read at request time from a file you name (regular file, not a
  symlink, under your home folder, 8 to 200 visible characters). Redirects are not followed, proxy variables are ignored,
  the reply is capped at 256 KiB and times out after 3 seconds. Only the outreach count and application deadline dates are
  used; every other field is ignored.
- **Vitalis counts**: the database file is opened with `mode=ro` plus `PRAGMA query_only=1` (never `immutable`), must be a
  regular file under your home folder, and the columns are checked before any query. Only `activity_log` dates and
  `sleep_log` night/bed/wake times are read; the duration is worked out, compared with your sleep target and discarded.
  Free text, notes, conditions, medications, symptoms, labs and mood are not on the allowlist and are never selected.

Anything wrong with a source (missing file, bad token, wrong schema version, malformed values, an exception in the reader)
becomes "unavailable: <reason>" on that row and never an error page.

## The nudge

Settings > Notifications has a **Balance check-in** switch (off by default). When on, the daemon looks at most every 15
minutes and sends at most one notice per week, only while the early warning is active. It is a soft nudge: it obeys the
master switch, snooze, minimum gap, quiet hours, the daily nudge budget, Do Not Disturb and the 72-hour hold after a
crisis-held capture, exactly like the weekly-review nudge. It is stored with the existing notification kind
`review_prompt`, so no CHECK constraint changed.

## Limits you should know

- Counts by day (exercise, sleep, relationship) mean two entries on one day count once.
- Logging a block in the quick log and also marking the same block done counts twice for deep work and rest.
- A protected block you confirmed from a suggestion counts once its time has passed (its title holds the area's word).
  If you also log it in the quick log, deep work and rest count it twice (days-based measures still count one day).
- Sleep: a night you logged but that was under your target counts as logged, not as "at target". The Today card then says
  how many nights are logged instead of "Nothing counted yet this week".
- Vitalis activity counts any logged activity as exercise. The sleep-night rule needs readable bed/wake times.
