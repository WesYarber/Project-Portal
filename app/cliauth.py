"""An expired Claude CLI login is not a usage limit.

On wes-wm on 2026-12-15 the CLI's login reached its time limit and every run
died with "Failed to authenticate: this login reached its time limit and
cannot be renewed". That sentence holds "limit" and "reach", so the usage-limit
matcher read it as the allowance being spent and armed the scheduler's flat
60-minute backoff - which then also swallowed "run agent now" for an afternoon
with the live reading at session 29%, weekly 18%.

Now an auth failure is recognized on its own (`looks_like_auth_failure`),
arms no backoff, and is recorded here instead. While it stands:

* the dashboard says "Claude CLI login expired - run `claude auth login`";
* scheduled work is held for `HOLD_MIN` after each failure, so an expired
  login costs two failed runs an hour rather than one a minute;
* a person's manual start is never held - it is how they find out the login
  works again.

Any run that succeeds clears it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from app import db

FAILED_AT_KEY = "cli_auth_failed_at"
DETAIL_KEY = "cli_auth_failed_detail"

HOLD_MIN = 30

MESSAGE = "Claude CLI login expired - run `claude auth login`"

# Lower-cased phrases the CLI prints when it cannot authenticate. Only read on
# a run that already failed, the same rule the usage-limit matcher follows.
_PHRASES = (
    "failed to authenticate",
    "authentication_error",
    "authentication failed",
    "invalid authentication credentials",
    "oauth token has expired",
    "login reached its time limit",
    "please run /login",
    "run `claude auth login`",
    "not logged in",
    "invalid api key",
)


def looks_like_auth_failure(*texts: str) -> bool:
    return any(p in (t or "").lower() for t in texts for p in _PHRASES)


def _parse(value: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def note_failure(detail: str = "", now: Optional[datetime] = None) -> None:
    now = now or datetime.now(timezone.utc)
    db.set_setting(FAILED_AT_KEY, now.isoformat(timespec="seconds"))
    db.set_setting(DETAIL_KEY, (detail or "").strip()[:300])


def note_ok() -> None:
    if db.get_setting(FAILED_AT_KEY):
        db.set_setting(FAILED_AT_KEY, "")
        db.set_setting(DETAIL_KEY, "")


def failed_at() -> Optional[datetime]:
    return _parse(db.get_setting(FAILED_AT_KEY) or "")


def expired() -> bool:
    """True from an auth failure until some run gets through."""
    return failed_at() is not None


def hold_seconds(now: Optional[datetime] = None) -> int:
    """How much longer scheduled work waits on the login; 0 when it does not."""
    at = failed_at()
    if at is None:
        return 0
    now = now or datetime.now(timezone.utc)
    left = (at + timedelta(minutes=HOLD_MIN) - now).total_seconds()
    return max(0, int(left))


def status() -> dict:
    return {
        "expired": expired(),
        "message": MESSAGE,
        "detail": db.get_setting(DETAIL_KEY) or "",
        "since": db.get_setting(FAILED_AT_KEY) or "",
    }
