"""The one rule a person's "start a run now" answers to.

Wes, 2026-12-15, after "run agent now" on wes-wm silently did nothing for an
afternoon: "make sure I can always start runs manually unless my usage is all
the way used up." What had actually blocked him was the scheduler's backoff,
armed by a flat 60-minute guess after a run failed on an expired CLI login -
the live reading beside it said session 29%, weekly 18%.

So a manual start (run agent now, a note sent with "and run" or "parallel",
waking a paused run, a run requested over the external API, "run X" on
Telegram) is refused for exactly one reason: a FRESH live usage reading shows a
window the run would draw on at 100%. That is the 5-hour session window, the
weekly window, or the per-model weekly window of the model the run resolves to
(after the Fable -> Opus fallback, so a full Fable window refuses nothing while
Opus has room). Nothing else refuses it - not `backoff_until`, not pacing, the
daily budget, the parallel cap, saturation or quiet hours; those govern the
scheduler's own work.

With no reading, or a stale one, the start goes through. A person asked, and
the worst case is a run that meets the wall and parks itself for the window
(app/limitpause.py), which is cheaper than a button that lies.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from app import gemini, limits

# "All the way used up". Deliberately not the 95% the scheduler's own fallback
# uses: that one is a forecast, and this is a refusal of a person's request.
EXHAUSTED_AT_PERCENT = 100.0

# The model families the usage endpoint scopes a window to, by the display
# name it uses. Matched as a substring, so a pinned full id
# (`claude-fable-5-2`) and a bare alias (`fable`) find the same window.
_FAMILIES = {"fable": "Fable", "opus": "Opus", "sonnet": "Sonnet", "haiku": "Haiku"}


@dataclass
class Refusal:
    """Why a manual start was refused: which window, and when it reopens."""
    windows: list[str]
    resets_at: Optional[datetime]

    @property
    def message(self) -> str:
        which = " and ".join(self.windows)
        noun = "window is" if len(self.windows) == 1 else "windows are"
        if self.resets_at is None:
            return f"Not started: your Claude {which} {noun} at 100%."
        left = int((self.resets_at - datetime.now(timezone.utc)).total_seconds())
        return (
            f"Not started: your Claude {which} {noun} at 100% - runs can start again "
            f"at {self.resets_at.astimezone(timezone.utc).strftime('%H:%M UTC')} "
            f"(in {limits.humanize_until(max(0, left))})."
        )

    @property
    def short(self) -> str:
        """The few words that fit beside a button."""
        if self.resets_at is None:
            return "usage at 100%"
        return f"usage at 100% until {self.resets_at.astimezone(timezone.utc).strftime('%H:%M UTC')}"


def _family(model: str) -> str:
    m = (model or "").lower()
    for key, name in _FAMILIES.items():
        if key in m:
            return name
    return ""


def refusal(model: str = "", snapshot: Optional[dict] = None) -> Optional[Refusal]:
    """None when a manual start may go ahead; otherwise why not.

    `model` is the model the run would spawn with (already through the usage
    fallback); its per-model window is checked alongside the account-wide
    ones. Empty checks the account-wide windows only.
    """
    if gemini.is_gemini(model):
        # Every window read here is a Claude one, and a Gemini run draws on none.
        return None
    snap = limits.cached() if snapshot is None else snapshot
    if not snap.get("ok") or snap.get("stale"):
        return None
    family = _family(model)
    full = [
        w for w in (snap.get("windows") or [])
        if float(w.get("percent") or 0.0) >= EXHAUSTED_AT_PERCENT
        # The account-level Opus window only refuses a run that is Opus.
        and (w.get("key") != "seven_day_opus" or family == "Opus")
    ]
    if family:
        full += [
            w for w in (snap.get("scoped") or [])
            if str(w.get("model") or "").lower() == family.lower()
            and float(w.get("percent") or 0.0) >= EXHAUSTED_AT_PERCENT
        ]
    if not full:
        return None
    moments = [limits._parse_iso(w.get("resets_at")) for w in full]  # noqa: SLF001
    moments = [m for m in moments if m is not None]
    # Every full window has to reopen before a run gets anywhere, so the
    # latest of their resets is the honest "try again at".
    return Refusal(
        windows=[str(w.get("label") or w.get("key") or "usage") for w in full],
        resets_at=max(moments) if moments else None,
    )


def for_project(project, task: str = "") -> Optional[Refusal]:
    """`refusal` for the model a manual run on `project` would use."""
    from app import agent_runner  # local: agent_runner is heavy and imports much

    try:
        model = agent_runner.resolve_model(project, task)
    except Exception:  # noqa: BLE001 - an unreadable model must not block a person
        model = ""
    return refusal(model)
