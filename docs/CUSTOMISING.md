# Customising Momentum

Everything here is in the web app under **Settings**. Choices are saved in the app's own database (not in the browser), apply to every page, and every control is a plain form: nothing needs JavaScript except the optional keyboard shortcuts.

## Appearance (Settings > Appearance)

| Setting | Choices | Notes |
|---|---|---|
| Theme | Follow my system (default), Light, Dark, High contrast | Body text reaches at least 4.5:1 contrast in every theme (a test checks it). High contrast is white on black with a yellow accent and ignores the accent setting. |
| Accent colour | Blue (default), Green, Purple, Orange, Rose, Teal, or your own `#rrggbb` | A custom colour must differ from the theme's page colour by at least 3:1 (both light and dark pages when the theme follows your system). Otherwise you get a plain message and what you typed stays in the form. Link and button-label colours are computed so text always reaches 4.5:1. |
| Density | Comfortable (default), Compact | Spacing only. |
| Text size | Small, Medium (default), Large | Scales everything (rem units). |
| Always reduce motion | off by default | Your system's reduced-motion setting is always honoured; this forces it. |
| Keyboard shortcuts | off by default | `c` Capture; `g` then `t` Today, `c` Capture, `p` Plan, `g` Goals, `h` Habits, `r` Reminders, `v` Review, `x` Context, `s` Settings; `?` opens this list. They never fire while you type in a field. |
| Cards on Today | all shown, default order | Up / Down / Hide / Show buttons per card. Hidden cards stay available on their own pages. |
| Reset to defaults | button | Removes every appearance choice. |

Colours, spacing, type sizes, focus ring, the 44 px minimum target size and motion rules come from the shared suite tokens (`static/suite-tokens.css`, from `the shared design tokens`; every colour pair is tested against WCAG AA). Planner only adds your accent on top. The edge of a field or button uses its own 3:1 colour, because a pale grey edge is hard to see.

How it works: the server writes the choices onto the `<html>` element as `data-*` attributes and serves the accent colours from `/theme.css` (same origin, cached by `ETag`), so the strict Content-Security-Policy (no inline styles or scripts) is unchanged.

## Notifications (Settings > Notifications)

| Setting | Default | Notes |
|---|---|---|
| Master switch | on | Off: nothing is shown on the desktop; every notice still lands in the inbox. |
| Reminders | on | Reminders you set and the catch-up digest. |
| Plan check-ins | on | The short morning plan. Also needs "Send a short plan for the day" on the main Settings page. |
| Suggested adjustments | on | The one notice about a tight plan. Also needs the suggestions choice on the main Settings page. |
| Weekly review | off | One notice on Sunday that the weekly review is ready (skipped if that week was already opened, or there is nothing to look back on). Not sent on a later day. |
| Items past their date | off | A short note, at most once every 72 hours, when open items have a date that has passed. It only counts and names them; nothing is moved or changed. |
| Quiet hours | 21:30 to 08:00 | Soft nudges wait. Reminders you set yourself still go out. |
| Soft nudges per day | 6 | The nudge budget. |
| Minimum minutes between nudges | 0 (off) | 0 to 240. Does not hold reminders you set. |
| Pause 15 / 60 minutes | off | Holds everything, including due reminders; they are sent after the pause. |
| Send a test notification | button | Ignores the switches, quiet hours and pause. |

The page shows two status lines in words: `Desktop notifications: working | not available: <reason> | not tested yet` and `Reminder service: running | not running`. The inbox lists the last 20 notices, including ones that were only kept in the inbox.

Weekly-review and overdue-style nudges do not exist in the daemon, so there are no switches for them. The daemon's kinds are reminders, the catch-up digest, the daily plan and the adjustment notice.

### Running the reminder service

Notices are sent by the reminder daemon, a systemd **user** service. Nothing is enabled unless you run:

```
momentum notify install --dry-run   # prints the unit file and the systemctl steps; changes nothing
momentum notify install             # writes ~/.config/systemd/user/momentum.service, enables and starts it
momentum notify status
momentum notify uninstall           # disables it and removes the file
```

The commands are idempotent. The unit template is `src/momentum/packaging/momentum.service`.
