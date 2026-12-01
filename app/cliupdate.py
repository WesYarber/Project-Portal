"""Running `claude update` for Wes, when a model pin is waiting on it.

The portal adopts a new model the day it ships (app/modeladopt.py), but an
adopted id is often newer than the installed Claude CLI can spawn, so the pin
is *gated*: runs degrade to the previous model and every page that names the
model keeps naming the new one. For two months the portal's answer to that was
a notification and a settings-page warning saying "run `claude update` here".
Wes, 2026-12-01, having read neither the way they were meant:

    "I have it saying Fable 5.2, but in the log it says 5.1"

The gate had been open since 2026-11-10. His standing answer on models is
"Always adopt the new models - no need to ask", and a step he is asked to do by
hand is a step the portal should be doing: so when a pin is gated and this
switch is on (`cli_auto_update`, on unless switched off), the daily model check
runs `claude update` itself, re-reads the version, and the existing
`cleared_gates()` loop announces the model going live.

Why this is safe to do underneath a running portal: the native install is a
symlink at `~/.local/bin/claude` into `~/.local/share/claude/versions/<v>`.
`claude update` downloads the new version beside the old one and repoints the
link, so a `claude -p` already running keeps its open binary and the next spawn
gets the new one. `config.cli_version()` notices the repointed link through its
binary stamp, so no restart is needed for the gate to open.

What it does not do: update when nothing is gated. A CLI that spawns every pin
it is asked to is left alone - an update nobody needed is a change nobody asked
for, and the CLI's own autoupdater exists for the general case.

The last attempt is kept in one setting (`cli_update_last_json`) so the
settings page can say what happened, and so a failing update is tried again at
most once a day rather than every tick.
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from typing import Optional

from app import config, db

log = logging.getLogger(__name__)

SETTING_ENABLED = "cli_auto_update"
LAST_KEY = "cli_update_last_json"

# A full CLI download is a couple of hundred megabytes; fifteen minutes is
# generous on a slow link and still bounded, which matters because the daily
# check runs on the worker's loop (in a thread, but the check waits on it).
TIMEOUT = 900.0


def enabled() -> bool:
    """On unless explicitly switched off, like every other watcher switch."""
    return (db.get_setting(SETTING_ENABLED) or "1") == "1"


def last_attempt() -> dict:
    """The last run of `claude update` the portal made. Never raises."""
    try:
        blob = json.loads(db.get_setting(LAST_KEY) or "")
    except (TypeError, ValueError):
        blob = None
    return blob if isinstance(blob, dict) else {}


def _remember(result: dict) -> None:
    try:
        db.set_setting(LAST_KEY, json.dumps(result))
    except Exception:  # noqa: BLE001 - the record is a convenience, the update is the point
        log.exception("Could not record the CLI update attempt")


def _spawn(timeout: float):
    """The one subprocess. A seam: tests/conftest.py replaces it, because a
    real `claude update` under the suite would change the CLI underneath every
    other test - and did, once, before the seam existed."""
    return subprocess.run(
        ["claude", "update"],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_update(timeout: float = TIMEOUT) -> dict:
    """Run `claude update` once and say what happened. Blocking; never raises.

    Returns {"ok", "before", "after", "changed", "output", "error", "at"}.
    `ok` is the subprocess exiting 0; `changed` is whether the version read
    afterwards differs from the one read before, which is the thing the gate
    actually turns on. The CLI prints "Successfully updated from X to Y" or
    "already up to date" on its own, and both are kept in `output` for the
    journal.
    """
    before = config.cli_version()
    result = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "before": before,
        "after": before,
        "ok": False,
        "changed": False,
        "output": "",
        "error": "",
    }
    try:
        proc = _spawn(timeout)
        result["output"] = ((proc.stdout or "") + (proc.stderr or "")).strip()[-2000:]
        result["ok"] = proc.returncode == 0
        if proc.returncode != 0:
            result["error"] = f"claude update exited {proc.returncode}"
    except FileNotFoundError:
        result["error"] = "no `claude` on PATH"
    except subprocess.TimeoutExpired:
        result["error"] = f"claude update did not finish in {int(timeout)}s"
    except (OSError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc) or exc.__class__.__name__
    # Read the version again whatever happened: a partial failure that still
    # repointed the link is a success as far as the gate is concerned, and a
    # "success" that left the same version is what `changed` is for.
    after = config.refresh_cli_version()
    result["after"] = after
    result["changed"] = after != before
    _remember(result)
    if result["changed"]:
        log.info("claude update: %s -> %s", before, after)
    elif result["error"]:
        log.warning("claude update failed: %s", result["error"])
    else:
        log.info("claude update: still %s", after)
    return result


def update_if_gated() -> Optional[dict]:
    """The daily check's hook: run the update only when a pin is waiting on it.

    None when nothing was attempted - the switch is off, or every pin already
    spawns. Otherwise the `run_update` result, which the caller hands to the
    "it is live now" announcement so the news says who ran the update.
    """
    if not enabled():
        return None
    if not config.degraded_models():
        return None
    return run_update()
