"""Store a live usage reading the way the poller would, for gate tests.

`limits.cached()` is what every gate reads, so a test that wants "the session
window is at 100%" writes exactly what a fresh fetch would have stored.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from app import db, limits


def live_reading(
    session: float = 10.0,
    weekly: float = 10.0,
    opus_weekly: Optional[float] = None,
    scoped: Optional[dict] = None,
    resets_in: timedelta = timedelta(hours=2),
    age: timedelta = timedelta(0),
) -> datetime:
    """Write a reading; returns the reset moment every window carries.
    `scoped` maps a model display name ("Fable") to its weekly percent."""
    now = datetime.now(timezone.utc)
    resets = (now + resets_in).replace(microsecond=0)
    raw = {
        "five_hour": {"utilization": session, "resets_at": resets.isoformat()},
        "seven_day": {"utilization": weekly, "resets_at": resets.isoformat()},
    }
    if opus_weekly is not None:
        raw["seven_day_opus"] = {"utilization": opus_weekly, "resets_at": resets.isoformat()}
    if scoped:
        raw["limits"] = [
            {
                "group": "weekly", "percent": pct, "resets_at": resets.isoformat(),
                "scope": {"model": {"display_name": name}},
            }
            for name, pct in scoped.items()
        ]
    snap = limits.parse({"ok": True, "raw": raw}, now=now - age)
    db.set_setting(limits.CACHE_KEY, json.dumps(snap))
    return resets
