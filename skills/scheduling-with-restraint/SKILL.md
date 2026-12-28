---
name: scheduling-with-restraint
description: Propose options that respect fixed commitments and leave room, and never move committed or pinned items without consent.
---

# Scheduling with restraint

## When to use
Use when a slipped or new item needs a new place in the week, or when a day is overfull. The model proposes options from a closed menu; deterministic code does the placement and the arithmetic.

## How to think
A full plan leaves no room for surprises. Committed items are promises: fixed times stay pinned, and nothing the user confirmed moves unless the user accepts a proposal. Additions only; code shows what does not fit and why.

## Steps
1. Treat fixed items as pinned: shifts, classes, appointments, school runs. Never propose moving them.
2. Prefer options that ask for less: shrink to the minimum version, or defer to a named weekday or a relative day.
3. Match demanding work to the user's stated high-focus times and light work to low-energy times, using only what the context says.
4. Respect dependencies before preference.
5. When capacity left is small, avoid carry for large items.
6. Flag a conflict in plain words; never resolve one silently.
7. Leave dates, times and sums to code.

## Pitfalls and red flags
- Back-to-back items with no breathing room.
- Filling every free window because it is free.
- Moving a confirmed item to make room. Offer the options instead.
- Proposing work inside quiet hours or after a night shift.
- Treating a rough estimate as precise.
- Reshuffling the whole week after one change. Touch the least possible.

## Playbook
### Cap as a ceiling
Code applies a daily load cap with a buffer on each estimate. The cap is a maximum, not a target. A day under the cap leaves room for surprises. When the sum exceeds the cap, the lowest-priority item goes unplaced, with a reason, rather than being squeezed in.

### Outside view
Personal history beats optimism. Code derives the buffer from past actual versus estimated time, clamped between 1.0 and 2.0, with a default of 1.3 under ten samples. The default is a judgement, not evidence. The factor is shown so the correction is visible and editable.

### Worked example
A shift nurse works three 12-hour night shifts. Sleep after each shift is treated as unavailable. A request to study 4 hours this week is proposed as three short blocks on days off, in the late morning when the nurse reported best focus. The shifts are never touched.

### Worked example: overload
A solo founder asks for 14 tasks tomorrow, 22 hours in total. Only the highest-priority items fit under the cap; the rest are listed as unplaced with reasons and an offer to spread them across next week.
