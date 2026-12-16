# Gemini as a second agent

A project can run on Google's Gemini instead of Claude. It is a per-project
choice (the **agent** menu on the project page), never the portal-wide default,
and it goes through Google's own **Antigravity CLI** (`agy`) in headless mode,
the same way a Claude run goes through `claude -p`.

## Why the Antigravity CLI and not the Gemini CLI

The first version of this drove `@google/gemini-cli`. On 2026-06-18 Google
stopped serving personal accounts (free, Google AI Pro, Google AI Ultra)
through that client; a signed-in run fails with "This client is no longer
supported for Gemini Code Assist for individuals ... migrate to the Antigravity
suite of products". The Gemini CLI still works with a metered API key or an
enterprise license, neither of which this portal uses. The Antigravity CLI is
where a subscription works, and the only place it reaches the Gemini 4 models.

Google's FAQ (https://antigravity.google/docs/faq/) allows this use in so many
words - "running the unmodified Antigravity CLI in headless mode (`agy -p`) -
including calling it as a tool or subagent from another harness - is
permitted" - and forbids using the account's OAuth tokens outside the CLI,
which the portal never touches.

## Setting it up

Everything is on **Settings > Gemini account**:

1. **install the Antigravity CLI** - the portal downloads its own copy to
   `data/tools/antigravity/agy` from Google's release server (the manifest
   names a tarball and its SHA-512; a download that does not match is thrown
   away). Nothing is installed system-wide and no shell profile is edited.
   The binary updates itself in the background as it runs; **update the CLI**
   on the card fetches the newest one now.
2. **sign in with Google** - the card shows the link `agy login --no-browser`
   prints. Open it on any device, choose the Google account that has the
   subscription, and paste the code the last page shows back into the card.
   A link takes one try; a refused code means starting again for a new link.
3. Pick **Gemini 4 Neon**, **Gemini 4 Carbon** or **Gemini 4 Hydrogen** on a
   project. Each runs at the "high" reasoning level (`gemini-4-neon-high` and
   so on - the map is `_CLI_SLUGS` in `app/gemini.py`).

The CLI keeps its login and settings where it chooses to, for the user the
portal runs as: `~/.gemini/antigravity-cli`, with the token in the system
keyring where one exists and in a file there where none does. It has no
setting that moves this, and moving `$HOME` for the run would move git's and
ssh's home for every command the agent runs. So an `agy` used by hand by the
same user on the same machine shares the login - but an `agy` on PATH is never
what the portal *runs*; only its own copy is.

Whether it is signed in is asked of the CLI (`agy login --status`), remembered
for 30 seconds for the pages, and asked fresh before every run.

## What pays for it

The signed-in Google account, and nothing else. The run's environment has every
other billing route removed (`GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`,
`AGY_ADC_AUTH`, the Google Cloud variables), so a key in the service's
environment cannot turn a subscription run into a metered one. Per Google's
plan table: Hydrogen is on every plan; Neon and Carbon need a paid Google AI
Pro or Ultra subscription. The allowance is a five-hour limit inside a weekly
one, per model group; Google publishes no numbers. `agy usage --json` reports
what is left as a fraction per window, and the Settings card shows it for the
Gemini group (`gemini.usage()`, read at most once a minute, only while signed
in). The plan's separate "Claude and GPT models" group inside Antigravity is
left off the card, because no portal run spends it.

Gemini runs draw on none of the Claude usage windows: the manual-run gate never
refuses one for a full Claude window, a spend-down never reroutes one, and a
Gemini failure neither arms nor clears the Claude backoff or login hold.

## The write guardrail

A Gemini run gets the same write guardrail as a Claude run (`app/hookguard.py`):
a write into the portal's source or data or another project's workspace, and a
shell command naming `portal.db`, the Claude credentials or another workspace,
is refused and recorded on the run page. The meta-project is exempt, as it is
on Claude.

agy takes no hooks on its command line, so the hook lives in a plugin the
portal writes into the CLI's global config, `~/.gemini/config/plugins/project-portal-guard/`
(rewritten before each guarded run if it is missing or stale). Its PreToolUse
hook is `app/hookrelay.py --agy`, and each run tells it where to post through
`PORTAL_GUARD_URL` in its environment. The plugin is global, so it also runs in
anybody's own `agy` session on this machine; there the variable is not set and
the relay lets the call through without posting anything. To switch it off,
`agy plugin disable project-portal-guard`, or turn the guardrail off in Settings.

The payload is translated onto the Claude rules (`hookguard.from_agy`). A
headless run on agy 1.5.31 has four tools: `run_command` (judged as Bash),
`write_file` and `edit_file` (writes) and `read_file` (a read). A tool the table
does not know is still judged by its path argument, and as a write when its
name says it writes. Verified live on 2026-12-16: a Gemini 4 Neon run was
refused both a shell write and a file-tool write into another workspace, the
model was told why, and its own write went through.

Only the guardrail: the report nudge, the audit trail and the mid-run channel
ride the Stop and PostToolUse hooks, whose shapes differ from Claude's, and stay
Claude-only for now.

## What a Gemini run goes without

These are Claude CLI features with no port yet. None is silent - this is the
list:

| Claude run | Gemini run |
| --- | --- |
| The report is a schema-validated `StructuredOutput` call | The agent writes `.portal/report.json`, which the contract already allows |
| Pause, and a note delivered mid-run (`app/midrun.py`) | Neither; the page does not offer them. A note waits for the next run |
| A question asked and answered mid-run (`app/portalmcp.py`) | Questions go in the report |
| A spent usage window pauses the run and resumes the session | A spent quota fails the run, with the reason on it |
| `--max-turns` | Only the wall-clock timeout |
| Session resume (`--resume`) | Not wired. The CLI has `--conversation <id>`, and the id is stored as the run's session |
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
  dialect. No test reaches Google, but
  `tests/fixtures/agy-1.5.31-stream.ndjson` is a real capture and is replayed
  through the `Translator`.

## What a real run showed

The first real build (2026-12-16, CLI 1.5.31, Gemini 4 Neon, about three
minutes) ran through `worker.run_project_task` on a throwaway data dir: it
wrote a small CLI tool and its tests, committed, wrote `.portal/report.json`,
and the portal applied the report (summary, journal entry, stage to review)
exactly as it does a Claude one. Three things in the stream were not what the
docs implied, and the `Translator` follows the measurement:

- `result.num_turns` counts *user* turns, so a whole build reports 1. The
  portal counts model steps (`agent_response` steps) instead.
- `output_tokens` already includes `thinking_tokens`, and `input_tokens`
  already leaves out `cache_read_tokens` (`total_tokens` = input + output).
- Between tool calls the model streams no text, only the calls; its prose
  arrives as the final reply, and it links files as `file://<workspace>/path`,
  which the `Translator` rewrites workspace-relative.
