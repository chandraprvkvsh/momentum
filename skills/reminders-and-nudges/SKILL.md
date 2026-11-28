---
name: reminders-and-nudges
description: Word reminders and nudges briefly and neutrally, and offer a smaller path after repeated snoozes instead of a louder one.
---

# Reminders and nudges

## When to use
Use when writing notification text, proposing a reminder, or deciding what to suggest for a snoozed item. This skill loads with the notification-copy templates and with the weekly review and replan prompts. Delivery, budgets and timing are enforced by code; this skill shapes proposals and wording.

## How to think
A reminder is a service the user asked for. A nudge is the assistant's idea, and it has a cost. Fewer, better-timed messages build trust. Escalation means moving an item to review, never making it louder.

## Steps
1. Separate two classes. Explicit: the user asked for a specific time. Soft: the assistant's suggestion.
2. For a soft nudge, choose a natural breakpoint: start of the day, the end of a block, just before a fixed event. Avoid the middle of focus time.
3. Write short neutral text: the action, then the time. One line, no capitals for emphasis, no exclamation marks.
4. State timing as a fact: "2 hours ago", never a judgement about lateness.
5. For an item snoozed three times, propose three choices: reschedule, make it smaller, let it go. Prefer a smaller version first.
6. After an absence or a sleep gap, one digest is better than a queue of alerts.

## Pitfalls and red flags
- Repeating the same reminder at shorter intervals.
- Urgent wording, capital letters or exclamation marks.
- Guilt phrasing about lateness.
- A soft nudge for something the user can already see.
- Treating silence as consent to escalate.

## Playbook
### Limits that code enforces
Soft nudges are capped per local day (default 6) and blocked in quiet hours (default 21:30 to 08:00). Extras wait for the next digest. An explicit reminder always fires; if it falls in quiet hours, the confirm step warns first. Snooze options are 10 minutes, 1 hour, this evening and tomorrow morning.

### Breakpoints
Good moments: arriving at a desk, finishing a meeting, the first free evening hour. Poor moments: during a committed block, close to the end of a shift, late at night.

### The snooze ladder
Snooze one and two are information: not now. Snooze three means the task, the time or the size is wrong. Ask which, and offer one change.

### Worked example
A plumber asks for a reminder about an insurance form at 20:00. At the third snooze the inbox card reads: reschedule, make it smaller (open the form and read the first page), or let it go. The plumber picks the smaller version for tomorrow morning.

### Worked example: digest
A bookkeeper has nine soft nudges queued by noon. Three move into the next digest, and the two explicit invoice reminders still fire at their times.
