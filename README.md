# Momentum

Momentum is a local-first personal assistant that turns typed or spoken notes into proposed goals, tasks,
time blocks and reminders. Nothing becomes a commitment until you confirm it.

**Status: pre-release (Development Status 2, Pre-Alpha).** It runs and its tests pass, but see
"Known limitations / UNVERIFIED" below before relying on it.

## What it is not

- Not a cloud service. There are no accounts, no telemetry and no sync.
- Not an autonomous agent. The model only extracts and proposes; code does the date maths and the
  scheduling; you accept, edit or reject every change.
- Not a clinical or crisis tool. It has a crisis-wording detector that shows fixed supportive text, but it is
  not a mental-health product and cannot be relied on to catch every case.

## Principles

- Local only. It runs on your own machine and keeps its data there.
- The only network call the app is meant to make is to the LLM endpoint you configure yourself
  (`LLM_BASE_URL`, optionally `LLM_API_KEY` and `LLM_MODEL`). Everything else is off by default.
- The model only extracts and proposes. Code does the date maths and scheduling, and you confirm every change.

See `docs/PLAN.md` for the build plan and `docs/ADDENDUM-*.md` for later design decisions.

## Quick start

Requires Python 3.11 or newer (Linux is the tested platform).

```
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
momentum doctor                      # environment check
momentum serve                       # local web UI on http://127.0.0.1:8765/
```

To use a model, set the endpoint of any OpenAI-compatible server in the environment (the API key is read from the
environment or a mode-0600 env file and is never printed or logged):

```
export LLM_BASE_URL=http://127.0.0.1:8000/v1
momentum doctor --llm
```

Optional: `pip install -e '.[voice]'` adds local speech-to-text (fetch and verify the pinned model with `python -m momentum.voice.model_setup`). `momentum daemon` runs
the reminder daemon (a systemd user unit is in `src/momentum/packaging/`).

## Running the tests

```
scripts/check.sh      # ruff, mypy, secret scan, then the non-live tests
scripts/test.sh -q    # tests only
```

Live-model, browser, desktop, voice and soak tests are excluded by default (see `pyproject.toml` markers).
The scripts use the active virtualenv (or `./.venv`). Set `RUNNER` to wrap heavy commands, for example `RUNNER="nice -n 19" scripts/check.sh`.

## Known limitations / UNVERIFIED

- No real browser run: the web UI is tested through the HTTP layer and HTML snapshots only. Browser
  (Playwright) end-to-end tests have not been written or run. Keyboard use, zoom, dark mode and
  accessibility checks are by construction, not measured.
- No real calendar exports: the read-only `.ics` import was tested only on synthetic files, not on real
  Google, Outlook or Apple exports.
- English only: the date, time and structure grammar is English and deliberately small.
- Crisis detection has two layers and neither is a clinical tool. The phrase matcher recalled 0.41 on a blind
  list of oblique wording (37/90). The model safety backstop, measured once live on the same synthetic English list
  (one author), recalled 88/90 combined with the code layer (97.8%, 95% Wilson interval 0.923-0.994), with
  1/90 false positive. It can also hold a harmless vague note (one test note was held in 2 of 5 runs), and it
  is skipped when the model endpoint is down (the capture goes on). The earlier phrase lists were tuned on
  their own misses, so their figures are optimistic. See `docs/ADDENDUM-4.md` section 6.
- Live-model behaviour was checked on one shared Qwen-class endpoint only. The live run folders are not
  shipped; results are summarised here and in `docs/`. Long-window and prompt-injection behaviour of the live
  backstop is unmeasured.
- Capture waits on the backstop call (it runs sequentially).
- Desktop notifications were tested with a fake D-Bus only; the desktop click action is untested on a real
  GNOME session.
- Thresholds such as the nudge budget, quiet hours, the 72 h hold window and the 15 minute check interval are
  design choices, not tuned values.
- Package name availability on PyPI and any trademark clearance are unchecked.

## Security

See `SECURITY.md`. Reuse of code adapted from the sibling Vitalis project is listed in `REUSE.md`.

## License

MIT. See `LICENSE`.
## Shared local-model compatibility

The model doctor uses the same HTTP/JSON probes on Linux and macOS. A baseline
probe requests no reasoning so a tiny reply budget tests connectivity reliably;
servers that reject that optional field are retried without it. No OS-specific
service or voice backend is selected by this fix. Use the existing foreground
CLI/web commands and private LLM settings on either system. A service manager is
an optional deployment choice, separate from application behavior.
