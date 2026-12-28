"""The reminder daemon (PLAN section 5.2): a separate process that never calls the LLM or the network.

- `tick`      one 30 s pass: heartbeat, zone check, materialise, select, policy, claim-send-record
- `loop`      the long-lived loop and the `momentum daemon` entry point
- `notifiers` D-Bus, notify-send, capture (tests) and a disabled ntfy stub
- `copy`      deterministic notification text plus the copy-lint (no model text is ever shown)
- `budget`    nudge budget and quiet hours
- `dnd`       Do Not Disturb probe (recorded, never blocks sending)
- `snooze`    snooze options, the three-snooze policy and notification action handling
"""
