"""Signing the portal's Antigravity CLI in from the portal itself.

`agy login --no-browser` wants a terminal: it prints a Google sign-in link and
waits for the authorization code (or the whole callback URL) to be pasted at
its prompt. This module is that terminal. The Settings card starts the CLI on a
pseudo-terminal, shows the link the CLI printed, and types the pasted code into
the CLI's own prompt.

Unlike `claudelogin`, nothing here speaks OAuth. The CLI mints the link, the
CLI exchanges the code, the CLI stores its own credentials; the portal only
carries text between it and a web page. That is deliberate, and it is also the
line Google's terms draw: the unmodified CLI may be driven by another program,
but the account's tokens may not be handled outside it.

Read off CLI 1.5.31, and worth knowing when this breaks:

- it prints "Open this URL in a browser to sign in with Google:", the link,
  and "Paste the authorization code (or full callback URL) and press Enter:";
- a refused code prints `Error: token exchange failed: oauth2: "invalid_grant"
  "Bad Request"` and the CLI exits 1 - there is no second try, so a new attempt
  is a new link;
- a good code exits 0, after which `agy login --status` exits 0, which is what
  `gemini.signed_in` asks.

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

# How long a link stays on the card. The CLI itself waits as long as it is
# left to; this only stops a forgotten attempt holding a process open.
PENDING_TTL_SEC = 10 * 60
# How long to wait for the CLI to print its link, and for it to answer a code.
LINK_WAIT_SEC = 45.0
ANSWER_WAIT_SEC = 40.0

_URL = re.compile(r"https://accounts\.google\.com/\S+")
_ANSI = re.compile(r"\x1b\[[0-9;?<>=]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\x1b[=>]")
_FAILED = re.compile(r"^Error:\s*(.*)", re.MULTILINE)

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
    """Start the CLI's sign-in on a pseudo-terminal."""
    argv = gemini.launcher()
    if argv is None:
        return None
    master, slave = os.openpty()
    env = gemini.spawn_env(os.environ.copy())
    try:
        proc = subprocess.Popen(
            argv + ["login", "--no-browser"],
            stdin=slave, stdout=slave, stderr=slave,
            env=env,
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
    gemini.forget_probe()
    text = _read_until(session, lambda t: "authorization code" in t and _URL.search(t), LINK_WAIT_SEC)
    links = _URL.findall(text)
    if not links:
        _end(session)
        if gemini.signed_in():
            # No link, and the CLI says it is signed in: nothing to do, and
            # worth saying so.
            _last_result = {"ok": True, "already": True}
        else:
            tail = " ".join(text.split())[-300:]
            _last_result = {"ok": False, "error": f"The Antigravity CLI did not offer a sign-in link. It said: {tail or 'nothing'}"}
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
        # Not sent: the prompt reads one line, the CLI gives a link exactly one
        # try, and a stray half of a paste would spend it.
        _last_result = {"ok": False, "error": "Paste the code Google showed you, on its own."}
        return _last_result
    session = _session
    before = len(_clean(session["seen"]))
    try:
        os.write(session["fd"], code.encode() + b"\r")
    except OSError as exc:
        cancel()
        _last_result = {"ok": False, "error": f"The Antigravity CLI stopped before the code could be sent ({exc})."}
        return _last_result

    # The CLI answers by exiting: 0 with the login stored, 1 with an "Error:"
    # line. Either way this attempt is over, so the session is ended below.
    text = _read_until(session, lambda t: False, ANSWER_WAIT_SEC)
    try:
        # The terminal closes a moment before the exit status can be read.
        session["proc"].wait(timeout=2)
        exited = True
    except subprocess.TimeoutExpired:
        exited = False
    cancel()
    gemini.forget_probe()
    if gemini.signed_in():
        _last_result = {"ok": True}
        return _last_result
    refusal = _FAILED.search(text[before:])
    words = refusal.group(1).strip() if refusal else ""
    hint = " Start again for a fresh link - the old one will not work again."
    if words:
        error = f"Google refused that code ({words})." + hint
    elif not exited:
        error = "The Antigravity CLI did not answer in time." + hint
    else:
        error = "The Antigravity CLI did not confirm the sign-in." + hint
    _last_result = {"ok": False, "error": error}
    return _last_result


def sign_out() -> None:
    """Forget the Google login. Runs on a Gemini model stop until it is redone."""
    cancel()
    gemini._run_cli(["logout"])  # noqa: SLF001
    gemini.forget_probe()
