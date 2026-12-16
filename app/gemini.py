"""Gemini as a second agent a project can run on, through Google's own CLI.

A run on a Gemini model is `agy` (the Antigravity CLI) in headless mode where a
Claude run is `claude -p`: same workspace, same prompt on stdin, same wall
clock, same lease on the checkout. What pays for it is the Google account
signed in on the Settings card - a Google AI Pro or Ultra subscription - so
nothing here ever reads or sets a Gemini API key: a key would move the person
from a flat subscription onto a meter, which this portal never does without
being asked.

**Why `agy` and not the Gemini CLI.** This module first drove
`@google/gemini-cli`. Google stopped serving consumer accounts (free, AI Pro,
AI Ultra) through that client on 2026-06-18: a signed-in run dies with "This
client is no longer supported for Gemini Code Assist for individuals. ...
migrate to the Antigravity suite". The Antigravity CLI is the replacement, and
the only way a subscription reaches the current models (Gemini 4 Neon, Carbon,
Hydrogen). Google's FAQ permits exactly this use - "running the unmodified
Antigravity CLI in headless mode (`agy -p`) - including calling it as a tool or
subagent from another harness" - and forbids the thing this module never does:
handling the account's OAuth tokens outside the CLI.

Three things are this module's whole job:

- **Where the CLI is.** The portal downloads its own copy of the binary to
  `data/tools/antigravity/agy` (Google's release manifest, checksum verified).
  An `agy` that happens to be on PATH is ignored. The CLI has no setting that
  moves its state, so its login and settings are where it puts them for this
  user: `~/.gemini/antigravity-cli` (the token in the system keyring where
  there is one, a file there where there is not). Pointing `$HOME` somewhere
  else for the run would also move git's, ssh's and bun's idea of home for
  every command the agent runs, which is worse.
- **The argv, environment and stdin of a run** (`build_cmd`, `spawn_env`,
  `stdin_payload`).
- **Translating its event stream** (`Translator`). The CLI's `stream-json` is
  its own dialect; everything downstream of the spawn - the live console, the
  run log, the result fields - reads Claude's. Translating at the pipe keeps
  every one of those readers ignorant of which agent ran.

What a Gemini run does NOT have yet, on purpose rather than by oversight, is
listed in docs/gemini.md: the PreToolUse guardrail, the mid-run question
channel, the schema-validated report tool and session resume are all wired for
the Claude CLI only. The report arrives the way the agent contract already
allows for any agent without the tool: `.portal/report.json`.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import platform
import subprocess
import tarfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app import config

log = logging.getLogger("portal.gemini")

# (value, label) pairs for the project page's agent picker. The values are the
# portal's own aliases and are what lands in `projects.model` and `runs.model`;
# `cli_model` turns one into the CLI's slug at the spawn boundary. The CLI
# refuses an unknown slug outright (exit 1, status ERROR) rather than falling
# back, so a slug Google retires shows up as a failed run that names it.
MODEL_CHOICES: list[tuple[str, str]] = [
    ("gemini-neon", "Gemini 4 Neon"),
    ("gemini-carbon", "Gemini 4 Carbon"),
    ("gemini-hydrogen", "Gemini 4 Hydrogen"),
]
MODEL_VALUES = [value for value, _ in MODEL_CHOICES]
# Each at the "high" reasoning level, which every one of the three has.
_CLI_SLUGS = {
    "gemini-neon": "gemini-4-neon-high",
    "gemini-carbon": "gemini-4-carbon-high",
    "gemini-hydrogen": "gemini-4-hydrogen-high",
}

# Google's release server for the CLI, as read out of its own installer
# (https://antigravity.google/cli/install.sh): a manifest per platform naming
# the version, the tarball and its SHA-512.
MANIFEST_BASE = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
# The one member of the tarball that is wanted.
_TAR_MEMBER = "antigravity"

# How long a reading of "installed? signed in? which version?" is reused. Every
# project page asks (the agent picker grays Gemini out when it is not ready),
# and the answer costs two short subprocesses.
PROBE_TTL_SEC = 30.0
# (monotonic time, reading), or None when the next ask must look again.
_probe_cache: Optional[tuple[float, dict]] = None


def is_gemini(model: Optional[str]) -> bool:
    return (model or "").strip() in _CLI_SLUGS


def cli_model(alias: str) -> str:
    """The value handed to `agy --model` for one of this portal's aliases."""
    return _CLI_SLUGS.get(alias, alias)


def label(model: str) -> str:
    return dict(MODEL_CHOICES).get(model, model)


# --- where it lives ----------------------------------------------------------

def tool_dir() -> Path:
    return config.DATA_DIR / "tools" / "antigravity"


def binary() -> Path:
    return tool_dir() / "agy"


def launcher() -> Optional[list[str]]:
    """The argv prefix that starts the CLI, or None when it is not installed.

    Only the portal's own copy counts: an `agy` on PATH is not looked for.
    """
    path = binary()
    if not path.is_file() or not os.access(path, os.X_OK):
        return None
    return [str(path)]


def installed() -> bool:
    return launcher() is not None


def _run_cli(args: list[str], timeout: float = 20.0) -> Optional[subprocess.CompletedProcess]:
    argv = launcher()
    if argv is None:
        return None
    try:
        return subprocess.run(
            argv + args, capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, env=spawn_env(os.environ.copy()),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("agy %s did not finish: %s", " ".join(args), exc)
        return None


def forget_probe() -> None:
    """Make the next status ask look again (after an install, sign-in or sign-out)."""
    global _probe_cache, _usage_cache
    _probe_cache = None
    _usage_cache = None


def _probe(fresh: bool = False) -> dict:
    """{"installed", "signed_in", "version"}, asked of the CLI itself.

    `agy login --status` exits 0 when signed in and 1 otherwise. It is asked
    rather than a credentials file being looked for, because where the token
    is kept depends on the machine (keyring or file) and is the CLI's business.
    """
    global _probe_cache
    now = time.monotonic()
    if not fresh and _probe_cache is not None and now - _probe_cache[0] < PROBE_TTL_SEC:
        return _probe_cache[1]
    reading = {"installed": installed(), "signed_in": False, "version": ""}
    if reading["installed"]:
        done = _run_cli(["--version"])
        if done is not None and done.returncode == 0:
            reading["version"] = (done.stdout or "").strip().splitlines()[-1] if done.stdout.strip() else ""
        done = _run_cli(["login", "--status"])
        reading["signed_in"] = done is not None and done.returncode == 0
    _probe_cache = (now, reading)
    return reading


def version() -> str:
    return _probe()["version"]


# How long a quota reading is reused. The Settings page is the only reader and
# `agy usage` is a network round trip to Google, so a reload a few seconds
# later does not ask again.
USAGE_TTL_SEC = 60.0
# (monotonic time, reading), or None when the next ask must look again.
_usage_cache: Optional[tuple[float, Optional[list[dict]]]] = None

_WINDOW_LABELS = {"5h": "five-hour limit", "weekly": "weekly limit"}


def _until(reset: str, now: datetime) -> str:
    """"2d 3h" / "2h 43m" / "12m" until an ISO time, or "" if there is none."""
    try:
        when = datetime.fromisoformat(reset.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return ""
    if when.tzinfo is None:
        return ""
    secs = max(0, int((when - now).total_seconds()))
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes:02d}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def parse_usage(payload: dict, now: Optional[datetime] = None) -> list[dict]:
    """The quota groups out of `agy usage --json`, in words for the card.

    Only the groups this portal spends are kept: Google's plan also carries a
    "Claude and GPT models" allowance inside Antigravity, which no portal run
    touches, so printing it would be a number with nothing to decide.
    """
    now = now or datetime.now(timezone.utc)
    data = ((payload or {}).get("command") or {}).get("data") or {}
    groups = []
    for group in data.get("groups") or []:
        name = str(group.get("name") or "")
        if not name.lower().startswith("gemini"):
            continue
        buckets = []
        for bucket in group.get("buckets") or []:
            fraction = bucket.get("remaining_fraction")
            if not isinstance(fraction, (int, float)) or isinstance(fraction, bool):
                continue
            window = str(bucket.get("window") or "")
            buckets.append({
                "window": window,
                "label": _WINDOW_LABELS.get(window, str(bucket.get("name") or window)),
                "percent_left": max(0, min(100, round(fraction * 100))),
                "resets_in": _until(str(bucket.get("reset_time") or ""), now),
            })
        # Shortest window first: the five-hour limit is the one that bites.
        buckets.sort(key=lambda b: 0 if b["window"] == "5h" else 1)
        if buckets:
            groups.append({"name": name, "buckets": buckets})
    return groups


def usage(fresh: bool = False) -> Optional[list[dict]]:
    """How much of the Google allowance is left, or None when it cannot be read.

    Asked only of a signed-in CLI: a signed-out one has no account to report
    on. A failed read is remembered for the TTL too, so a Google outage does not
    put a 20-second wait on every Settings load.
    """
    global _usage_cache
    now = time.monotonic()
    if not fresh and _usage_cache is not None and now - _usage_cache[0] < USAGE_TTL_SEC:
        return _usage_cache[1]
    reading: Optional[list[dict]] = None
    if ready():
        done = _run_cli(["usage", "--json"])
        if done is not None and done.returncode == 0:
            try:
                reading = parse_usage(json.loads(done.stdout or ""))
            except ValueError:
                reading = None
    _usage_cache = (now, reading)
    return reading


def _platform() -> Optional[str]:
    """The release server's name for this machine, or None if it has no build."""
    system = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system())
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower()
    )
    if system is None or arch is None:
        return None
    return f"{system}_{arch}"


def _fetch(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - a fixed https URL
        return response.read()


def install(timeout: float = 600.0) -> tuple[bool, str]:
    """Install (or update) the CLI into `tool_dir()`. (ok, detail).

    Google's installer is a shell script that fetches a manifest, downloads the
    tarball it names, checks the SHA-512 and copies one binary out. This does
    the same four steps and skips the fifth (`agy install`, which edits the
    person's shell profile to put it on PATH - the portal never needs that).
    """
    name = _platform()
    if name is None:
        return False, f"Google publishes no Antigravity CLI for {platform.system()} {platform.machine()}."
    try:
        manifest = json.loads(_fetch(f"{MANIFEST_BASE}/{name}.json", 30.0))
        url, want, latest = str(manifest["url"]), str(manifest["sha512"]).lower(), str(manifest.get("version") or "")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return False, f"Could not read Google's release manifest: {exc}"
    if not url.startswith("https://") or not want:
        return False, "Google's release manifest did not name a download."
    if installed() and latest and _probe(fresh=True)["version"] == latest:
        return True, f"Antigravity CLI {latest} is already the newest"
    tool_dir().mkdir(parents=True, exist_ok=True)
    staged = tool_dir() / "agy.new"
    try:
        # Held in memory rather than streamed to disk (about 130 MB packed,
        # 350 MB unpacked): every write in app/ goes through Path.write_bytes,
        # which is the one door the test suite fences.
        blob = _fetch(url, timeout)
        if hashlib.sha512(blob).hexdigest() != want:
            return False, "The download did not match Google's checksum, so it was thrown away."
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            member = tar.extractfile(_TAR_MEMBER)
            if member is None:
                return False, "The download did not contain the CLI."
            del blob
            staged.write_bytes(member.read())
        staged.chmod(0o755)
        # Atomic, so a run already executing the old binary keeps its inode.
        os.replace(staged, binary())
    except (OSError, tarfile.TarError, KeyError) as exc:
        return False, f"Installing the Antigravity CLI failed: {exc}"
    finally:
        staged.unlink(missing_ok=True)
    forget_probe()
    return True, f"Antigravity CLI {latest or version()} installed"


def signed_in() -> bool:
    """Does the CLI say it holds a Google login?"""
    return _probe()["signed_in"]


def ready() -> bool:
    reading = _probe()
    return reading["installed"] and reading["signed_in"]


def status(fresh: bool = False) -> dict:
    """What the Settings card and the agent picker show. Never a token."""
    reading = _probe(fresh)
    if not reading["installed"]:
        state = "missing"
    elif not reading["signed_in"]:
        state = "signed_out"
    else:
        state = "ok"
    return {"state": state, **reading}


def unavailable_reason() -> str:
    """Why a Gemini run cannot start right now, in words for a person; "" if it can.

    Always a fresh look: this is asked once per run, right before the spawn,
    and a cached "signed in" would start a run the CLI is about to refuse.
    """
    state = status(fresh=True)["state"]
    if state == "missing":
        return "Google's Antigravity CLI is not installed - install it under Settings > Gemini account."
    if state == "signed_out":
        return "Gemini is not signed in - sign in under Settings > Gemini account."
    return ""


# --- one run -----------------------------------------------------------------

# -- the write guardrail -------------------------------------------------------
#
# agy takes no hooks on its command line (its `--settings` carries no hooks
# key), but it loads a plugin's `hooks.json` from its global config, and a
# hook's process inherits the CLI's environment. So the guardrail is one
# portal-owned plugin, written once, whose PreToolUse hook is the portal's
# relay in `--agy` mode; each run says where to post by setting GUARD_ENV.
# A session without the variable - Wes's own `agy` in a terminal - is let
# through by the relay without a post. Measured on 1.5.31: a deny stops the
# tool call and the model is told the reason.

GUARD_ENV = "PORTAL_GUARD_URL"
GUARD_PLUGIN = "project-portal-guard"


def config_root() -> Path:
    """agy's global customization root. Fixed by the CLI, like its login."""
    return Path.home() / ".gemini" / "config"


def guard_plugin_files() -> dict[str, str]:
    """The plugin's two files, as they should read for this checkout."""
    import sys

    relay = Path(config.APP_ROOT).resolve() / "app" / "hookrelay.py"
    hooks = {
        "portal-guard": {
            "PreToolUse": [{
                # Every tool: a tool the relay's table does not know is still
                # judged by its arguments rather than skipped by the matcher.
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": f"'{sys.executable}' '{relay}' --agy",
                    # Inside it the relay gives up on a silent portal first
                    # (hookrelay.POST_RETRY_SEC), so it decides, not the CLI.
                    "timeout": 15,
                }],
            }],
        },
    }
    manifest = {
        "name": GUARD_PLUGIN,
        "description": "Project Portal's write guardrail for the Gemini runs it spawns. "
        "Does nothing in a session the portal did not start.",
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2) + "\n",
        "hooks.json": json.dumps(hooks, indent=2) + "\n",
    }


def ensure_guard_plugin() -> bool:
    """Write the guard plugin where agy looks for it, if it is missing or
    stale (a checkout that moved, a new interpreter). True when it is in
    place. Never raises: a run starts unguarded rather than not at all, the
    same fail-open the Claude hooks keep."""
    try:
        folder = config_root() / "plugins" / GUARD_PLUGIN
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in guard_plugin_files().items():
            target = folder / name
            try:
                if target.read_text() == text:
                    continue
            except OSError:
                pass
            tmp = target.with_name(f".{name}.tmp")
            tmp.write_text(text)
            os.replace(tmp, target)
        return True
    except Exception:  # noqa: BLE001 - fail open, loudly
        log.exception("Could not install the Gemini guard plugin; this run is unguarded")
        return False


def spawn_env(base: dict[str, str], guard_url: Optional[str] = None) -> dict[str, str]:
    """The environment of a Gemini run.

    Every way the CLI could bill something other than the signed-in Google
    account is taken out: an API key, application-default credentials or a
    custom endpoint inherited from the service's environment would turn a
    subscription run into a metered one without a word.

    `guard_url` is where this run's guardrail hook posts (see GUARD_ENV); an
    inherited value is dropped when there is none, so a run never posts with
    another run's token.
    """
    env = dict(base)
    env.pop(GUARD_ENV, None)
    if guard_url:
        env[GUARD_ENV] = guard_url
    for name in (
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
        "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID",
        "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_ACCESS_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS",
    ):
        env.pop(name, None)
    return env


def build_cmd(model: str, json_schema: Optional[str] = None) -> Optional[list[str]]:
    """The argv for a headless run, or None when the CLI is not installed.

    No prompt in it, for the reason `agent_runner.build_cmd` gives, and here
    for a second one: `-p` takes the prompt as its value, and a single argv
    entry tops out at 128 KiB on Linux, which the busiest projects' prompts
    pass. `--input-format stream-json` reads it from stdin instead (see
    `stdin_payload`) and is headless by itself. `--dangerously-skip-permissions`
    is this CLI's auto-approve; without it a tool call that would need a yes is
    "soft-denied" and the run carries on having done nothing.

    `json_schema` is the run report's schema (`report_schema.py`), the same
    string a Claude run gets. agy 1.5.31 makes the model's final reply conform
    to it and hands the parsed object back as the result's
    `structured_output`, which the `Translator` passes through - so a Gemini
    report arrives schema-shaped instead of depending on the agent writing
    `.portal/report.json` (which still works as the fallback).
    """
    prefix = launcher()
    if prefix is None:
        return None
    cmd = prefix + [
        "--model", cli_model(model),
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--dangerously-skip-permissions",
    ]
    if json_schema:
        cmd += ["--json-schema", json_schema]
    return cmd


def stdin_payload(prompt: str) -> str:
    """The prompt as the one NDJSON line `--input-format stream-json` reads.

    The CLI runs a turn per line and exits when stdin closes and the turn in
    flight completes, so one line then EOF is one run.
    """
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


_QUOTA_WORDS = ("quota", "resource_exhausted", "resource exhausted", "rate limit", "usage limit", "429")
_AUTH_WORDS = (
    "authentication required", "authentication failed", "not signed in", "invalid_grant", "unauthenticated",
)


def looks_out_of_quota(*texts: str) -> bool:
    blob = " ".join(t for t in texts if t).lower()
    return any(word in blob for word in _QUOTA_WORDS)


def looks_like_auth_failure(*texts: str) -> bool:
    blob = " ".join(t for t in texts if t).lower()
    return any(word in blob for word in _AUTH_WORDS)


class Translator:
    """The Antigravity CLI's stream-json events, re-told as Claude's.

    Shapes on the way in (https://antigravity.google/docs/cli/headless/, and
    the error result read off CLI 1.5.31), one NDJSON object per line:

        {"event":"init","conversation_id":..,"init":{"cwd":..,"tools":[..],"model":..}}
        {"event":"step_update","step_update":{"step_index":3,"state":"ACTIVE"|"DONE",
            "step_type":"user_input"|"agent_response"|"tool"|"checkpoint",
            "text_delta":..,"tool_name":..,
            "tool_info":{"name":..,"parameters":{..},"output":..,"error":{"type":..,"message":..}}}}
        {"event":"result","result":{"conversation_id":..,"status":"SUCCESS"|"ERROR"|..,
            "response":..,"error":..,"num_turns":..,
            "usage":{"input_tokens","output_tokens","thinking_tokens","cache_read_tokens","total_tokens"}}}

    Read off a real build on CLI 1.5.31 (2026-12-16), and not what one would
    guess: the result's `num_turns` counts *user* turns (1 for a whole build),
    so the turn count is the model steps seen instead; `output_tokens` already
    includes `thinking_tokens`; and `input_tokens` already leaves out
    `cache_read_tokens` (`total_tokens` is input + output). The model links
    files as `file://<cwd>/path`, a dead link on any other device, so those are
    rewritten workspace-relative. `tests/fixtures/agy-1.5.31-stream.ndjson` is
    that capture.

    `text_delta` is incremental. A reply is held and released as one message
    when its step is DONE or something else starts, so the console shows
    sentences rather than one line per token burst. A tool step's parameters
    and output are both on its DONE event, so the call and its result are told
    together.
    """

    def __init__(self) -> None:
        self._text: list[str] = []
        self._last_text = ""
        self._session_id: Optional[str] = None
        self._turns = 0
        # Model requests: one `agent_response` step each, DONE once.
        self._model_steps = 0
        self._cwd = ""
        # step_index of every tool call already told, so an ACTIVE and a DONE
        # for one step make one call.
        self._called: set = set()

    def _flush(self) -> list[dict]:
        text = self._local("".join(self._text).strip())
        self._text = []
        if not text:
            return []
        self._last_text = text
        self._turns += 1
        return [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]

    def _local(self, text: str) -> str:
        """`file://<workspace>/x` links made workspace-relative."""
        if not self._cwd or "file://" not in text:
            return text
        root = "file://" + self._cwd.rstrip("/")
        return text.replace(root + "/", "")

    def _tool(self, step: dict) -> list[dict]:
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        index = step.get("step_index")
        tool_id = f"step-{index}"
        done = step.get("state") == "DONE"
        out = self._flush()
        # Told as soon as what it is doing is known - which may be while it is
        # still running - and in any case once it has finished.
        if index not in self._called and (params or done):
            self._called.add(index)
            self._turns += 1
            out.append({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": tool_id,
                "name": info.get("name") or step.get("tool_name") or "tool",
                "input": params,
            }]}})
        if done:
            error = info.get("error") if isinstance(info.get("error"), dict) else {}
            failed = bool(error)
            content = info.get("output")
            if failed and not content:
                content = error.get("message") or "tool failed"
            out.append({"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": tool_id,
                "content": str(content or ""), "is_error": failed,
            }]}})
        return out

    def feed(self, event: dict) -> list[dict]:
        etype = event.get("event")
        if etype == "init":
            init = event.get("init") if isinstance(event.get("init"), dict) else {}
            self._session_id = event.get("conversation_id") or None
            self._cwd = str(init.get("cwd") or "")
            tools = init.get("tools") if isinstance(init.get("tools"), list) else []
            return [{
                "type": "system", "subtype": "init",
                "session_id": self._session_id, "model": init.get("model"), "tools": tools,
            }]
        if etype == "step_update":
            step = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
            kind = step.get("step_type")
            if kind == "agent_response":
                self._text.append(str(step.get("text_delta") or ""))
                if step.get("state") != "DONE":
                    return []
                self._model_steps += 1
                return self._flush()
            if kind == "tool":
                return self._tool(step)
            # user_input is the prompt coming back (the portal wrote it and
            # does not need it in the log); a checkpoint is the CLI's own
            # bookkeeping. Neither interrupts a reply in progress.
            return []
        if etype == "result":
            out = self._flush()
            result = event.get("result") if isinstance(event.get("result"), dict) else {}
            failed = result.get("status") != "SUCCESS"
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            if failed:
                text = (
                    str(result.get("error") or "") or str(result.get("response") or "")
                    or f"Gemini run ended {result.get('status') or 'without a status'}"
                )
            else:
                text = self._local(str(result.get("response") or "").strip()) or self._last_text
            self._session_id = result.get("conversation_id") or self._session_id
            # Measured, see the class docstring: input already excludes the
            # cache (as Claude's does) and output already includes thinking.
            cached = int(usage.get("cache_read_tokens") or 0)
            out.append({
                "type": "result",
                "subtype": "error_during_execution" if failed else "success",
                "is_error": failed,
                "result": text,
                "session_id": self._session_id,
                "num_turns": self._model_steps or self._turns,
                "usage": {
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": cached,
                },
                # A subscription run. The CLI reports no price and the portal
                # does not invent one.
                "total_cost_usd": None,
            })
            # `--json-schema`'s parsed report, in the field a Claude result
            # carries it in, so `agent_runner._pick_report` reads both alike.
            # Only a dict is a report; anything else is left for the
            # `.portal/report.json` fallback.
            structured = result.get("structured_output")
            if not failed and isinstance(structured, dict):
                out[-1]["structured_output"] = structured
            return out
        return []
