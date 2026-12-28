<div align="center">

# Momentum

**A local-first planner that turns typed or spoken notes into goals, tasks and reminders that you confirm.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

</div>

**Status: pre-alpha.** Read [Limits](#limits) before relying on it.

## Contents

- [Why](#why)
- [Features](#features)
- [Quick start](#quick-start)
- [Configuration: bring your own model](#configuration-bring-your-own-model)
- [Connect to Jarvis](#connect-to-jarvis)
- [Sibling apps](#sibling-apps)
- [Architecture](#architecture)
- [Privacy](#privacy)
- [Safety](#safety)
- [Limits](#limits)
- [Contributing](#contributing)
- [Security](#security)
- [License](#license)

## Why

Plans often start as a messy note. Momentum turns that note into proposals. You accept, edit or reject each one.
Nothing becomes a commitment until you say so.

The model only reads your text and proposes. Code does the date, time and scheduling arithmetic.

It is **not** a cloud service: no accounts, no telemetry, no sync. It is **not** an autonomous agent.
It is **not** a clinical or crisis tool.

## Features

- Proposed goals, tasks and reminders from a note (needs a model).
- Manual tasks with no model.
- A web UI on your computer: today, goals, plan, reminders, review, context, settings.
- Desktop reminders from an optional daemon, with quiet hours and a nudge budget.
- Optional speech to text on your machine.
- Read-only `.ics` calendar import.
- Export to JSON or Markdown from settings.
- Repeating reminders, task priorities, and undoable bulk delete.
- Optional weekly [Balance](docs/BALANCE.md) view against targets you set.
- [Themes and optional desktop notifications](docs/CUSTOMISING.md).
- A crisis-wording check that shows fixed supportive text. It misses things; see [Safety](#safety).

## Quick start

You need Python 3.11 or newer. Linux is the tested platform.

From a copy of this repository:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
momentum doctor      # environment check
momentum serve       # web UI on http://127.0.0.1:8765/  (--port changes it)
```

Open `http://127.0.0.1:8765/`. No model is needed to start. Without one, notes are not turned into proposals,
but you can still add tasks by hand.

## Configuration: bring your own model

No model is bundled or chosen for you. Use any server with an OpenAI-compatible API, local or remote.

Set these in the environment, or as `KEY=VALUE` lines in `~/.config/momentum/llm.env` (must be mode 0600):

| Key | Meaning |
| --- | --- |
| `LLM_BASE_URL` | OpenAI-compatible base URL, for example `http://127.0.0.1:8000/v1` |
| `LLM_MODEL` | model ID your server serves (the web UI needs both this and the URL) |
| `LLM_API_KEY` | only if the server requires one |

```sh
export LLM_BASE_URL=http://127.0.0.1:8000/v1
export LLM_MODEL=your-model-id
momentum doctor --llm    # sends a few small probe requests
momentum serve
```

Non-secret settings (nudge budget, quiet hours, load cap, buffer) live in `~/.config/momentum/config.toml`.
Data lives in `~/.local/share/momentum/`. `XDG_CONFIG_HOME` and `XDG_DATA_HOME` move both.

### Optional extras

**Voice.**

```sh
pip install -e '.[voice]'
python -m momentum.voice.model_setup --download
```

This downloads a pinned model from Hugging Face. `--from-dir DIR` installs from a local folder instead, and
`--verify` checks it. `momentum transcribe FILE` prints the text of a short recording.
Set up voice with the commands above (`init` and `setup-voice` in the help text are placeholders).

**Reminders.** Run `momentum daemon`. A systemd user unit is in `src/momentum/packaging/`.

## Connect to Jarvis

[Jarvis](https://github.com/chandraprvkvsh/jarvis-personal-assistant-linux) is a local voice and chat assistant that asks before it changes anything that matters. Connected, you can ask what is due, add tasks and reminders, mark them done, and snooze, move or stop reminders.
Momentum keeps the data and remains usable in the browser.

**Jarvis for Linux** ([repository](https://github.com/chandraprvkvsh/jarvis-personal-assistant-linux)):

```sh
git clone https://github.com/chandraprvkvsh/jarvis-personal-assistant-linux.git
git clone https://github.com/chandraprvkvsh/momentum.git   # skip if you already have it
cd jarvis-personal-assistant-linux
./install.sh --no-voice        # or --native-audio for voice
export PATH="$HOME/.local/share/personal-assistant/venv/bin:$PATH"
pa setup                       # your model and what it may see
~/.local/share/personal-assistant/venv/bin/python -m pip install -e ../momentum
pa console up planner          # Momentum on 8765
pa console up reminders        # the reminder clock
pa serve                       # in a second terminal: pa open
```

No pip in that environment? Use `uv pip install --python ~/.local/share/personal-assistant/venv/bin/python -e ../momentum`.

If you already run `momentum serve` on port 8765 as the same user, skip the two `pa console` lines.

Check with `pa status` and `pa doctor`. Try "what's due today?" or "add a task to call the plumber tomorrow".

How it works, to build on it: Jarvis reads `app.db` read-only and writes through the web forms described under
[Connect from your own script](#connect-from-your-own-script). Its side is `src/personal_assistant/adapters/momentum.py`.

**Jarvis for macOS** ([repository](https://github.com/chandraprvkvsh/jarvis-personal-assistant-macos)): clone both side by side (keep Momentum's Git history), set up the model as
the Jarvis README says, then in the Jarvis folder run `python3 Tools/momentum_bridge/service.py install` and
`python3 Tools/momentum_bridge/service.py status`. It installs a pinned Momentum version and listens on
`127.0.0.1:8775`. This path has not been run on a Mac as part of these docs.

## Sibling apps

| Project | Role |
| --- | --- |
| [Momentum](https://github.com/chandraprvkvsh/momentum) | notes to confirmed goals, tasks, time blocks and reminders (pre-alpha) |
| [Vitalis](https://github.com/chandraprvkvsh/vitalis) | personal health record (pre-alpha) |
| [Project Wellbeing](https://github.com/chandraprvkvsh/project-wellbeing) | cited web research and guidance for everyday decisions (version 0.1.0) |

Each app keeps its own data and works on its own; they can share one model server. Momentum and Vitalis both default to
port 8765, so start one with `--port`. Full setup of all three: [docs/ECOSYSTEM.md](docs/ECOSYSTEM.md).

### Connect from your own script

This section shows how any script on the same computer can use Momentum.

**Step 1. Start it.**

```sh
momentum serve --port 8765
```

**Step 2. Know the rules.**

- Address: `http://127.0.0.1:8765`. It only listens on this computer.
- There is no login, no API key and **no JSON API**. Pages are HTML. Changes are HTML form posts.
- The `Host` header must be `127.0.0.1:8765` or `localhost:8765`.
- Every change needs two more things: an `Origin` header equal to `http://127.0.0.1:8765` or
  `http://localhost:8765`, and a CSRF token.
  The token is in the `momentum_csrf` cookie. Send it back as the `csrf_token` form field or the `x-csrf-token` header.

**Step 3. Make a change.** This example adds a task without using a model:

```sh
curl -s -c jar http://127.0.0.1:8765/ -o /dev/null            # get the cookie
token=$(awk '/momentum_csrf/ {print $7}' jar)
curl -s -b jar -H "Origin: http://127.0.0.1:8765" \
  --data-urlencode "csrf_token=$token" --data-urlencode "title=Example task" \
  -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/capture/manual      # 303 means accepted
```

Main endpoints:

| Request | What it does |
| --- | --- |
| `POST /capture/manual` | Add a task with no model (`title`, optional `next_action`, `estimate_min`, `due_date`) |
| `POST /capture` | Send a note (`text`, `source=text`). The model turns it into proposals |
| `POST /proposals/{id}/accept` | Accept one proposal (`/reject` refuses it) |
| `POST /tasks/{id}/done` | Mark a task done |
| `POST /instances/{id}/snooze` | Snooze a reminder (`option`) |

Leave accepting proposals to the person. That confirmation is the point of Momentum.

**Step 4. Read data.** Open the SQLite file **read-only**: `~/.local/share/momentum/app.db`
(or `$XDG_DATA_HOME/momentum/app.db`).

```sh
python3 -c "import sqlite3,os; c=sqlite3.connect('file:'+os.path.expanduser('~/.local/share/momentum/app.db')+'?mode=ro', uri=True); print(c.execute('PRAGMA user_version').fetchone(), [r[0] for r in c.execute(\"select name from sqlite_master where type='table'\")])"
```

Main tables: `tasks`, `goals`, `projects`, `time_blocks`, `reminders`, `captures`, `proposals`.
The layout is internal and can change. Check `PRAGMA user_version` first. Do not write to the file yourself.

## Architecture

The model reads your text and proposes; you confirm; code does the scheduling and stores the result in SQLite.

| Path | What is in it |
| --- | --- |
| `src/momentum/web/` | web pages, routes and security checks |
| `src/momentum/services/` | what each feature does |
| `src/momentum/planner/` | date and scheduling logic (no model) |
| `src/momentum/llm/` | model client, output validation, crisis backstop |
| `src/momentum/db/` | SQLite schema and migrations |
| `src/momentum/daemon/` | reminders and notifications |
| `src/momentum/voice/` | local speech to text |
| `prompts/`, `skills/` | text given to the model |
| `tests/` | tests (fake model server; no real model needed) |
| `evals/`, `scenarios/` | checks that run against a live model |
| `scripts/` | test, lint and scan scripts |
| `docs/` | design notes |

## Privacy

- No accounts, telemetry or sync in this code. Data is stored locally in SQLite; use full-disk encryption to protect it.
- At run time the app's model calls go only to `LLM_BASE_URL`. **If that is a remote service, your note text and
  related context are sent to it.** Keep it on `127.0.0.1` to stay on your machine.
- The voice model download contacts Hugging Face; installing packages contacts your package index.
- The web UI listens on `127.0.0.1` only.

## Safety

This is not a clinical or crisis tool. A phrase matcher, plus an optional second check by your model, looks for crisis
wording; on a hit it shows fixed supportive text and does not turn the note into tasks. It misses things (figures
below). If you may be in danger, contact your local emergency number or a crisis line.

## Limits

Items marked UNVERIFIED have not been checked.

- Not verified for this README: any live model, the voice model install and the systemd unit (UNVERIFIED here).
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
- Live-model behaviour was checked on one Qwen-class endpoint only. The live run folders are not
  shipped; results are summarised here and in `docs/`. Long-window behaviour of the live
  backstop is unmeasured.
- Capture waits on the backstop call (it runs sequentially).
- Desktop notifications were tested with a fake D-Bus only; the desktop click action is untested on a real
  GNOME session.
- Thresholds such as the nudge budget, quiet hours, the 72 h hold window and the 15 minute check interval are
  design choices, not tuned values.
- Package name availability on PyPI and any trademark clearance are unchecked.

## Contributing

Bug reports, tests, documentation and fixes are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

```sh
pip install -e '.[dev]'
scripts/test.sh -q    # tests only
scripts/check.sh      # ruff, mypy, secret scan, then tests
```

Live-model, browser, desktop, voice and soak tests are excluded by default (markers in `pyproject.toml`).
The scripts use the active virtualenv (or `./.venv`). Set `RUNNER` to wrap heavy commands, for example
`RUNNER="nice -n 19" scripts/check.sh`.

## Security

Report vulnerabilities privately; see [SECURITY.md](SECURITY.md). Design notes are in `docs/`. Reuse of code adapted from the sibling Vitalis project is listed in `REUSE.md`.

## License

MIT. See `LICENSE`. Bundled Unicode-derived data tables are under the Unicode License; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
