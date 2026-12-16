"""Gemini as a second agent a project can run on, through Google's own CLI.

A run on a Gemini model is `gemini` in headless mode where a Claude run is
`claude -p`: same workspace, same prompt on stdin, same wall clock, same lease
on the checkout. What pays for it is the Google account signed in on the
Settings card (a Google AI Pro or Ultra subscription raises the CLI's daily
request quota; see docs/gemini.md), so nothing here ever reads or sets a Gemini
API key - a key would move the person from a flat subscription onto a meter,
which this portal never does without being asked.

Three things are this module's whole job:

- **Where the CLI is.** The portal installs its own copy under
  `data/tools/gemini` with bun (the CLI is a Node program, and bun runs it), and
  gives it its own home directory there, so the login, the CLI's settings and
  its session files are all portal state under `data/` and nothing is written
  into the person's own `~/.gemini`.
- **The argv and environment of a run** (`build_cmd`, `spawn_env`).
- **Translating its event stream** (`Translator`). The CLI's `stream-json` is
  its own dialect; everything downstream of the spawn - the live console, the
  run log, the result fields - reads Claude's. Translating at the pipe keeps
  every one of those readers ignorant of which agent ran.

What a Gemini run does NOT have yet, on purpose rather than by oversight, is
listed in docs/gemini.md: the PreToolUse guardrail, the mid-run question
channel, the schema-validated report tool and session resume are all Claude
CLI features with no port here yet. The report arrives the way the agent
contract already allows for any agent without the tool: `.portal/report.json`.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from app import config

log = logging.getLogger("portal.gemini")

# (value, label) pairs for the project page's agent picker. The values are the
# portal's own aliases and are what lands in `projects.model` and `runs.model`;
# `cli_model` turns one into the CLI's alias at the spawn boundary. The CLI's
# aliases rather than pinned ids, because which Pro and Flash an account can
# reach is something the CLI works out from the login and this portal cannot.
MODEL_CHOICES: list[tuple[str, str]] = [
    ("gemini-pro", "Gemini Pro"),
    ("gemini-flash", "Gemini Flash"),
    ("gemini-auto", "Gemini (auto)"),
]
MODEL_VALUES = [value for value, _ in MODEL_CHOICES]
_CLI_ALIASES = {"gemini-pro": "pro", "gemini-flash": "flash", "gemini-auto": "auto"}

PACKAGE = "@google/gemini-cli"

# The CLI's own exit code for "no usable login" in headless mode (read out of
# 0.74.0: "Manual authorization is required but the current session is
# non-interactive").
AUTH_EXIT_CODE = 41


def is_gemini(model: Optional[str]) -> bool:
    return (model or "").strip() in _CLI_ALIASES


def cli_model(alias: str) -> str:
    """The value handed to `gemini -m` for one of this portal's aliases."""
    return _CLI_ALIASES.get(alias, alias)


def label(model: str) -> str:
    return dict(MODEL_CHOICES).get(model, model)


# --- where it lives ----------------------------------------------------------

def tool_dir() -> Path:
    return config.DATA_DIR / "tools" / "gemini"


def home_dir() -> Path:
    """The directory the CLI is told is $HOME (`GEMINI_CLI_HOME`)."""
    return tool_dir() / "home"


def credentials_path() -> Path:
    return home_dir() / ".gemini" / "oauth_creds.json"


def _settings_path() -> Path:
    return home_dir() / ".gemini" / "settings.json"


def _script() -> Path:
    return tool_dir() / "node_modules" / ".bin" / "gemini"


def _bun() -> Optional[str]:
    return shutil.which("bun") or shutil.which("bun", path=str(Path.home() / ".bun" / "bin"))


def launcher() -> Optional[list[str]]:
    """The argv prefix that starts the CLI, or None when it is not installed.

    Only the portal's own copy counts. A `gemini` that happens to be on PATH
    is somebody's interactive install with its own login and settings, and a
    run quietly riding it would be billed to whatever that login is.
    """
    bun = _bun()
    script = _script()
    if bun is None or not script.exists():
        return None
    return [bun, str(script)]


def installed() -> bool:
    return launcher() is not None


def version() -> str:
    try:
        meta = json.loads(
            (tool_dir() / "node_modules" / "@google" / "gemini-cli" / "package.json").read_text()
        )
        return str(meta.get("version") or "")
    except (OSError, ValueError):
        return ""


def install(timeout: float = 300.0) -> tuple[bool, str]:
    """Install (or update) the CLI into `tool_dir()` with bun. (ok, detail)."""
    bun = _bun()
    if bun is None:
        return False, "bun is not installed on this machine, and the Gemini CLI needs it (or Node) to run."
    tool_dir().mkdir(parents=True, exist_ok=True)
    try:
        done = subprocess.run(
            [bun, "add", f"{PACKAGE}@latest"],
            cwd=str(tool_dir()), capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"bun add did not finish: {exc}"
    if done.returncode != 0 or not _script().exists():
        tail = (done.stderr or done.stdout or "").strip().splitlines()[-3:]
        return False, "bun add failed: " + " / ".join(tail)
    return True, f"Gemini CLI {version()} installed"


def ensure_home() -> None:
    """Create the CLI's home and pin its login method to "sign in with Google".

    Without the pin an interactive start opens a which-login-method dialog
    instead of printing the sign-in link, and the Settings card has nothing to
    show. Only that one key is ours; anything else in the file is kept.
    """
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        settings = json.loads(path.read_text())
        if not isinstance(settings, dict):
            settings = {}
    except (OSError, ValueError):
        settings = {}
    security = settings.get("security") if isinstance(settings.get("security"), dict) else {}
    auth = security.get("auth") if isinstance(security.get("auth"), dict) else {}
    if auth.get("selectedType") == "oauth-personal":
        return
    settings["security"] = {**security, "auth": {**auth, "selectedType": "oauth-personal"}}
    path.write_text(json.dumps(settings, indent=2) + "\n")


def signed_in() -> bool:
    """Is there a Google login the CLI can refresh on its own?"""
    try:
        creds = json.loads(credentials_path().read_text())
    except (OSError, ValueError):
        return False
    return isinstance(creds, dict) and bool(creds.get("refresh_token"))


def ready() -> bool:
    return installed() and signed_in()


def status() -> dict:
    """What the Settings card and the agent picker show. Never a token."""
    is_installed = installed()
    is_signed_in = signed_in() if is_installed else False
    if not is_installed:
        state = "missing"
    elif not is_signed_in:
        state = "signed_out"
    else:
        state = "ok"
    return {
        "state": state,
        "installed": is_installed,
        "signed_in": is_signed_in,
        "version": version() if is_installed else "",
    }


def unavailable_reason() -> str:
    """Why a Gemini run cannot start right now, in words for a person; "" if it can."""
    state = status()["state"]
    if state == "missing":
        return "The Gemini CLI is not installed - install it under Settings > Gemini account."
    if state == "signed_out":
        return "Gemini is not signed in - sign in under Settings > Gemini account."
    return ""


# --- one run -----------------------------------------------------------------

def spawn_env(base: dict[str, str]) -> dict[str, str]:
    """The environment of a Gemini run.

    Every way the CLI could bill something other than the signed-in Google
    account is taken out: an API key or a Vertex project inherited from the
    service's environment outranks the login inside the CLI, and would turn a
    subscription run into a metered one without a word.
    """
    env = dict(base)
    for name in (
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID", "GOOGLE_CLOUD_ACCESS_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GEMINI_BASE_URL",
    ):
        env.pop(name, None)
    env["GEMINI_CLI_HOME"] = str(home_dir())
    env["GOOGLE_GENAI_USE_GCA"] = "true"
    # A run has no browser. Without this a login that has gone bad tries to
    # open one and waits; with it the CLI fails at once with AUTH_EXIT_CODE.
    env["NO_BROWSER"] = "true"
    return env


def build_cmd(model: str) -> Optional[list[str]]:
    """The argv for a headless run, or None when the CLI is not installed.

    No prompt in it, for the reason `agent_runner.build_cmd` gives: the prompt
    goes in on stdin, which is what makes the CLI headless in the first place.
    `--yolo` is this CLI's skip-permissions, and `--skip-trust` stops it asking
    whether the workspace folder is trusted - a question nobody is there for.
    """
    prefix = launcher()
    if prefix is None:
        return None
    return prefix + [
        "-m", cli_model(model),
        "--output-format", "stream-json",
        "--yolo",
        "--skip-trust",
    ]


_QUOTA_WORDS = ("quota", "resource_exhausted", "resource exhausted", "rate limit", "429")
_AUTH_WORDS = (
    "manual authorization is required", "failed to authenticate", "invalid_grant",
    "please run the gemini cli in an interactive terminal to log in", "unauthenticated",
)


def looks_out_of_quota(*texts: str) -> bool:
    blob = " ".join(t for t in texts if t).lower()
    return any(word in blob for word in _QUOTA_WORDS)


def looks_like_auth_failure(returncode: Optional[int], *texts: str) -> bool:
    if returncode == AUTH_EXIT_CODE:
        return True
    blob = " ".join(t for t in texts if t).lower()
    return any(word in blob for word in _AUTH_WORDS)


class Translator:
    """The Gemini CLI's stream-json events, re-told as Claude's.

    Shapes on the way in (read out of CLI 0.74.0's StreamJsonFormatter):

        {"type":"init","session_id":..,"model":..}
        {"type":"message","role":"user"|"assistant","content":..,"delta":true}
        {"type":"tool_use","tool_name":..,"tool_id":..,"parameters":{..}}
        {"type":"tool_result","tool_id":..,"status":"success"|"error","output":..,"error":{..}}
        {"type":"error","severity":"warning"|"error","message":..}
        {"type":"result","status":"success"|"error","error":{..},"stats":{..}}

    Assistant text arrives in fragments; they are held and released as one
    message when something else happens (a tool call, an error, the result),
    so the console shows sentences rather than one line per token burst. The
    last such message is the run's result text, which is what Claude's own
    `result` event carries and the portal stores as the run's summary.
    """

    def __init__(self) -> None:
        self._text: list[str] = []
        self._last_text = ""
        self._session_id: Optional[str] = None
        self._turns = 0
        self._errors: list[str] = []

    def _flush(self) -> list[dict]:
        text = "".join(self._text).strip()
        self._text = []
        if not text:
            return []
        self._last_text = text
        self._turns += 1
        return [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]

    def feed(self, event: dict) -> list[dict]:
        etype = event.get("type")
        if etype == "init":
            self._session_id = event.get("session_id") or None
            return [{
                "type": "system", "subtype": "init",
                "session_id": self._session_id, "model": event.get("model"), "tools": [],
            }]
        if etype == "message":
            # The CLI echoes the prompt back as a user message; the portal
            # wrote that prompt and does not need 100 KB of it in the log.
            if event.get("role") == "assistant":
                self._text.append(str(event.get("content") or ""))
            return []
        if etype == "tool_use":
            out = self._flush()
            self._turns += 1
            out.append({"type": "assistant", "message": {"content": [{
                "type": "tool_use",
                "id": event.get("tool_id"),
                "name": event.get("tool_name") or "tool",
                "input": event.get("parameters") if isinstance(event.get("parameters"), dict) else {},
            }]}})
            return out
        if etype == "tool_result":
            failed = event.get("status") == "error"
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            content = event.get("output")
            if failed and not content:
                content = error.get("message") or "tool failed"
            return self._flush() + [{"type": "user", "message": {"content": [{
                "type": "tool_result",
                "tool_use_id": event.get("tool_id"),
                "content": str(content or ""),
                "is_error": failed,
            }]}}]
        if etype == "error":
            message = str(event.get("message") or "").strip()
            if not message:
                return []
            if event.get("severity") == "error":
                self._errors.append(message)
            return self._flush() + [
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": f"[gemini {event.get('severity') or 'error'}] {message}"}
                ]}}
            ]
        if etype == "result":
            out = self._flush()
            failed = event.get("status") != "success"
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            stats = event.get("stats") if isinstance(event.get("stats"), dict) else {}
            if failed:
                text = str(error.get("message") or "") or "; ".join(self._errors) or "Gemini run failed"
            else:
                text = self._last_text
            cached = int(stats.get("cached") or 0)
            out.append({
                "type": "result",
                "subtype": "error_during_execution" if failed else "success",
                "is_error": failed,
                "result": text,
                "session_id": self._session_id,
                "num_turns": self._turns,
                # Gemini's "input_tokens" counts the cached part too; Claude's
                # does not, and the usage columns are Claude's.
                "usage": {
                    "input_tokens": max(int(stats.get("input_tokens") or 0) - cached, 0),
                    "output_tokens": int(stats.get("output_tokens") or 0),
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": cached,
                },
                # A subscription run. The CLI reports no price and the portal
                # does not invent one.
                "total_cost_usd": None,
            })
            return out
        return []
