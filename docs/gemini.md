# Gemini as a second agent

A project can run on Google's Gemini instead of Claude. It is a per-project
choice (the **agent** menu on the project page), never the portal-wide default,
and it goes through Google's own Gemini CLI in headless mode, the same way a
Claude run goes through `claude -p`.

## Setting it up

Everything is on **Settings > Gemini account**:

1. **install the Gemini CLI** - the portal installs its own copy with bun into
   `data/tools/gemini` (`bun add @google/gemini-cli`). The CLI is a Node
   program and bun runs it; nothing is installed system-wide.
2. **sign in with Google** - the card shows the CLI's sign-in link. Open it on
   any device, choose the Google account that has the subscription, and paste
   the code Google shows back into the card. The link is good for five minutes.
3. Pick **Gemini Pro**, **Gemini Flash** or **Gemini (auto)** on a project.

The CLI's home is `data/tools/gemini/home`, so the login, its settings and its
session files are portal state under `data/` and the machine's own `~/.gemini`
is never touched. A `gemini` that happens to be on PATH is ignored on purpose:
it has its own login, and a run must not be billed to it by accident.

## What pays for it

The signed-in Google account, and nothing else. The run's environment has every
other billing route removed (`GEMINI_API_KEY`, `GOOGLE_API_KEY`, the Vertex AI
variables), so a key in the service's environment cannot turn a subscription
run into a metered one. Per the CLI's own documentation as of 0.74: 1,000 model
requests a day on a free Google account, 1,500 on Google AI Pro, 2,000 on
Ultra. One agent run makes many model requests - one per turn.

Gemini runs draw on none of the Claude usage windows: the manual-run gate never
refuses one for a full Claude window, a spend-down never reroutes one, and a
Gemini failure neither arms nor clears the Claude backoff or login hold.

## What a Gemini run goes without

These are Claude CLI features with no port yet. None is silent - this is the
list:

| Claude run | Gemini run |
| --- | --- |
| The report is a schema-validated `StructuredOutput` call | The agent writes `.portal/report.json`, which the contract already allows |
| PreToolUse guardrail (`app/hookguard.py`) denies writes into the portal's data and other projects | No guardrail. The CLI's file tools stay inside the workspace on their own, but its shell is unrestricted |
| Pause, and a note delivered mid-run (`app/midrun.py`) | Neither; the page does not offer them. A note waits for the next run |
| A question asked and answered mid-run (`app/portalmcp.py`) | Questions go in the report |
| A spent usage window pauses the run and resumes the session | A spent quota fails the run, with the reason on it |
| `--max-turns` | Only the wall-clock timeout |
| A dollar figure per run | None; the CLI reports tokens, not a price |

Scheduled runs for a Gemini project are still held by the scheduler's own
Claude backoff when one is armed; a manual run is not.

## Where the code is

- `app/gemini.py` - where the CLI lives, the argv and environment of a run, and
  `Translator`, which re-tells the CLI's `stream-json` events in Claude's
  shapes at the pipe so the console, the run log and the result fields never
  learn which agent ran.
- `app/geminilogin.py` - the sign-in. The portal runs the CLI on a
  pseudo-terminal and carries the link and the code between it and the card;
  the CLI itself does the OAuth exchange and writes its own credentials.
- `tests/test_gemini.py` - driven by stub CLIs that speak the real one's
  dialect. No test reaches Google.
