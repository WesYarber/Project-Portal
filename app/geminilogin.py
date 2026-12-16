"""Signing the portal's Gemini CLI in from the portal itself.

The Gemini CLI's Google sign-in wants a terminal: start `gemini`, follow the
link it prints, paste the code it hands you back at its prompt. This module is
that terminal. The Settings card starts the CLI on a pseudo-terminal, shows the
link the CLI printed, and types the pasted code into the CLI's own prompt.

Unlike `claudelogin`, nothing here speaks OAuth. The CLI mints the link, the
CLI exchanges the code, the CLI writes its own credentials file; the portal
only carries text between it and a web page. That is deliberate: the tokens are
issued to Google's own client for Google's own CLI, and the surest way to keep
a subscription login looking exactly like one is for no other program to ever
handle the exchange.

Read out of CLI 0.74.0, and worth knowing when this breaks:

- with `NO_BROWSER=true` and the login method pinned in settings
  (`gemini.ensure_home`), an interactive start prints
  "Please visit the following URL to authorize the application:", the link, and
  the prompt "Enter the authorization code:";
- the prompt gives up after 5 minutes;
- a refused code prints "Failed to authenticate with authorization code: ..."
  and the CLI tries ONCE more with a brand-new link - the old link's code will
  never work, so the card must always show the newest link;
- a good code lands as `oauth_creds.json` in the CLI's home, which is what
  `gemini.signed_in` reads.

No secret renders: the card shows the link (public by nature), never the code
after it is sent, never a token.
"""
from __future__ import annotations

import logging
import os
import re
import select
import signal
import subprocess
import time
from typing import Optional

from app import gemini

log = logging.getLogger("portal.geminilogin")

# The CLI's own prompt timeout, less a margin: a card that offers a link the
# CLI has already stopped listening for is a dead end with no error.
PENDING_TTL_SEC = 5 * 60 - 20
# How long to wait for the CLI to print its link, and for it to answer a code.
LINK_WAIT_SEC = 45.0
ANSWER_WAIT_SEC = 40.0

_URL = re.compile(r"https://accounts\.google\.com/\S+")
_ANSI = re.compile(r"\x1b\[[0-9;?<>=]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\x1b[=>]")
_FAILED = re.compile(r"Failed to authenticate with authorization code:\s*(.*)")

# The one sign-in in progress: {"proc", "fd", "url", "created_at", "seen"}.
# Single slot, like claudelogin - a household portal signs one account in.
_session: Optional[dict] = None

# The outcome of the last attempt, for the card to show once. Never a token.
_last_result: Optional[dict] = None


def _clean(raw: bytes) -> str:
    return _ANSI.sub("", raw.decode(errors="replace")).replace("\r", "")


def _read_until(session: dict, done, timeout: float) -> str:
    """Pump the CLI's terminal into `session["seen"]` until `done(text)` or the
    time runs out or the CLI exits. Returns everything seen so far."""
    deadline = time.monotonic() + timeout
    fd = session["fd"]
    while True:
        text = _clean(session["seen"])
        if done(text):
            return text
        left = deadline - time.monotonic()
        if left <= 0:
            return text
        try:
            ready, _, _ = select.select([fd], [], [], min(left, 0.5))
        except (OSError, ValueError):
            return text
        if ready:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                return _clean(session["seen"])
            session["seen"] += chunk
        elif session["proc"].poll() is not None:
            return _clean(session["seen"])


def _end(session: Optional[dict]) -> None:
    if not session:
        return
    proc = session["proc"]
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - a SIGKILLed child reaps
        pass
    try:
        os.close(session["fd"])
    except OSError:
        pass


def _spawn() -> Optional[dict]:
    """Start the CLI interactively on a pseudo-terminal."""
    argv = gemini.launcher()
    if argv is None:
        return None
    gemini.ensure_home()
    master, slave = os.openpty()
    env = gemini.spawn_env(os.environ.copy())
    env["TERM"] = "xterm-256color"
    try:
        proc = subprocess.Popen(
            argv + ["--skip-trust"],
            stdin=slave, stdout=slave, stderr=slave,
            cwd=str(gemini.home_dir()), env=env,
            # Its own session, so the terminal is its controlling one and the
            # whole group can be killed without touching the portal.
            start_new_session=True, close_fds=True,
        )
    finally:
        os.close(slave)
    return {"proc": proc, "fd": master, "url": "", "seen": b"", "created_at": time.time()}


def begin() -> dict:
    """Start a sign-in, replacing any one in progress. Returns the result the
    card shows: {"ok": True, "url": ...} or {"ok": False, "error": ...}."""
    global _session, _last_result
    cancel()
    _last_result = None
    session = _spawn()
    if session is None:
        _last_result = {"ok": False, "error": gemini.unavailable_reason()}
        return _last_result
    text = _read_until(session, lambda t: "authorization code:" in t and _URL.search(t), LINK_WAIT_SEC)
    links = _URL.findall(text)
    if not links:
        _end(session)
        if gemini.signed_in():
            # A login that is still good never prints a link - the CLI just
            # starts. Nothing to do, and worth saying so.
            _last_result = {"ok": True, "already": True}
        else:
            tail = " ".join(text.split())[-300:]
            _last_result = {"ok": False, "error": f"The Gemini CLI did not offer a sign-in link. It said: {tail or 'nothing'}"}
        return _last_result
    session["url"] = links[-1]
    _session = session
    return {"ok": True, "url": session["url"]}


def pending(now: Optional[float] = None) -> Optional[dict]:
    """The sign-in in progress, or None once it has aged out or the CLI quit."""
    global _session
    if _session is None:
        return None
    now = time.time() if now is None else now
    if now - _session["created_at"] > PENDING_TTL_SEC or _session["proc"].poll() is not None:
        cancel()
        return None
    return {"url": _session["url"], "created_at": _session["created_at"]}


def cancel() -> None:
    global _session
    session, _session = _session, None
    _end(session)


def last_result() -> Optional[dict]:
    return _last_result


def finish(pasted: str) -> dict:
    """Type the pasted code into the CLI's prompt and report what it made of it."""
    global _session, _last_result
    code = (pasted or "").strip()
    if pending() is None or _session is None:
        _last_result = {"ok": False, "error": "That sign-in link has expired. Start again for a fresh one."}
        return _last_result
    if not code or any(ch.isspace() for ch in code):
        # Not sent: the prompt reads one line, and a stray half of a paste
        # would spend one of the CLI's two attempts.
        _last_result = {"ok": False, "error": "Paste the code Google showed you, on its own."}
        return _last_result
    session = _session
    before = len(_clean(session["seen"]))
    try:
        os.write(session["fd"], code.encode() + b"\r")
    except OSError as exc:
        cancel()
        _last_result = {"ok": False, "error": f"The Gemini CLI stopped before the code could be sent ({exc})."}
        return _last_result

    def answered(text: str) -> bool:
        return gemini.signed_in() or bool(_FAILED.search(text[before:]))

    text = _read_until(session, answered, ANSWER_WAIT_SEC)
    if gemini.signed_in():
        cancel()
        _last_result = {"ok": True}
        return _last_result
    refusal = _FAILED.search(text[before:])
    words = refusal.group(1).strip() if refusal else ""
    # The CLI tries once more with a new link; give it a moment to print it.
    text = _read_until(
        session, lambda t: len(_URL.findall(t[before:])) > 0 or session["proc"].poll() is not None, 8.0
    )
    fresh = _URL.findall(text[before:])
    if fresh and session["proc"].poll() is None:
        session["url"] = fresh[-1]
        session["created_at"] = time.time()
        hint = " A new link is below - the old one will not work again."
    else:
        cancel()
        hint = " Start again for a fresh link."
    if words:
        error = f"Google refused that code ({words})." + hint
    else:
        error = "The Gemini CLI did not confirm the sign-in." + hint
    _last_result = {"ok": False, "error": error}
    return _last_result


def sign_out() -> None:
    """Forget the Google login. Runs on a Gemini model stop until it is redone."""
    cancel()
    try:
        gemini.credentials_path().unlink()
    except FileNotFoundError:
        pass
