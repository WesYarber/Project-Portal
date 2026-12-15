"""A person's run press answers only to a usage window really at 100%.

Wes, 2026-12-15, from wes-wm: "make sure I can always start runs manually
unless my usage is all the way used up." What had blocked him was a flat-hour
backoff armed by an expired CLI login, with the live reading at session 29%,
weekly 18%, and a daily reflect retried every minute re-arming it. This file
pins each branch of the fix: the gate itself (app/manualgate.py), the run
button and "add note and run", an auth failure not being a usage limit
(app/cliauth.py), the scheduled-only login hold, and the reflect throttle.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from app import agent_runner, cliauth, db, main, manualgate, worker
from tests.test_stream import _emit, fake_claude  # noqa: F401 - fixture reuse
from tests.usage_reading import live_reading


@pytest.fixture
def client(temp_data_dir):
    return TestClient(main.app)


@pytest.fixture(autouse=True)
def _clean_worker_state():
    def reset():
        worker._inflight.clear()
        worker._wake = asyncio.Event()
        while not worker.manual_queue.empty():
            worker.manual_queue.get_nowait()

    reset()
    yield
    reset()


def journal_bodies(project_id: int) -> list[str]:
    return [row["content_md"] for row in db.list_journal(project_id)]


# --- the gate --------------------------------------------------------------


def test_no_reading_lets_a_press_through(temp_data_dir):
    """No reading at all is not a refusal: a person asked, and the worst case
    is a run that meets the wall and parks itself."""
    assert manualgate.refusal("opus") is None


def test_a_stale_reading_lets_a_press_through(temp_data_dir):
    live_reading(session=100.0, age=timedelta(minutes=30))
    assert manualgate.refusal("opus") is None


def test_just_under_100_lets_a_press_through(temp_data_dir):
    live_reading(session=99.9, weekly=99.9)
    assert manualgate.refusal("opus") is None


@pytest.mark.parametrize("which", ["session", "weekly"])
def test_an_account_window_at_100_refuses_with_its_reset(temp_data_dir, which):
    resets = live_reading(**{which: 100.0})
    refused = manualgate.refusal("opus")
    assert refused is not None
    assert refused.windows == [which]
    assert refused.resets_at == resets
    assert f"{which} window is at 100%" in refused.message
    assert resets.strftime("%H:%M UTC") in refused.message


def test_the_opus_weekly_window_refuses_only_an_opus_run(temp_data_dir):
    live_reading(opus_weekly=100.0)
    assert manualgate.refusal("opus") is not None
    assert manualgate.refusal("claude-opus-5-5") is not None
    assert manualgate.refusal("sonnet") is None
    assert manualgate.refusal("") is None


def test_a_per_model_window_refuses_only_that_model(temp_data_dir):
    live_reading(scoped={"Sonnet": 100.0})
    assert manualgate.refusal("sonnet") is not None
    assert manualgate.refusal("opus") is None


def test_a_full_fable_window_refuses_nothing_while_opus_has_room(temp_data_dir):
    """The run would fall back to Opus (limits.model_fallback), so the gate
    judges the model it would actually spawn with."""
    project = db.create_project("Thing", stage="active", slug="thing")
    db.update_project(project["id"], model="fable")
    live_reading(scoped={"Fable": 100.0})
    assert manualgate.for_project(db.get_project(project["id"])) is None


def test_two_full_windows_name_both_and_wait_for_the_later_reset(temp_data_dir):
    live_reading(session=100.0, weekly=100.0)
    refused = manualgate.refusal("opus")
    assert refused.windows == ["session", "weekly"]
    assert "windows are at 100%" in refused.message


def test_two_full_windows_wait_for_the_later_of_their_resets(temp_data_dir):
    """A run needs every full window open again, so the session reopening in
    an hour does not make "try again then" true while the week is spent."""
    from app import limits

    now = datetime.now(timezone.utc).replace(microsecond=0)
    soon, later = now + timedelta(hours=1), now + timedelta(days=3)
    snap = limits.parse({"ok": True, "raw": {
        "five_hour": {"utilization": 100.0, "resets_at": soon.isoformat()},
        "seven_day": {"utilization": 100.0, "resets_at": later.isoformat()},
    }}, now=now)
    refused = manualgate.refusal("opus", snapshot=snap)
    assert refused.resets_at == later


# --- the run button and "add note and run" ----------------------------------


def test_the_backoff_does_not_refuse_the_run_button(client):
    """The delete-the-fix direction for the button: a scheduler backoff with
    no full window in the reading still queues the run."""
    db.create_project("Thing", stage="active", slug="thing")
    later = datetime.now(timezone.utc) + timedelta(minutes=37)
    db.set_setting("backoff_until", later.isoformat(timespec="seconds"))
    live_reading(session=29.0, weekly=18.0)
    resp = client.post("/project/thing/run", follow_redirects=False)
    assert resp.status_code == 303
    assert worker.manual_queue.qsize() == 1


def test_a_full_window_refuses_the_run_button_and_says_when(client):
    project = db.create_project("Thing", stage="review", slug="thing")
    resets = live_reading(session=100.0)
    resp = client.post("/project/thing/run", follow_redirects=False)
    assert resp.status_code == 303
    assert "at 100%" in resp.text and resets.strftime("%H:%M UTC") in resp.text
    assert worker.manual_queue.qsize() == 0
    assert any("session window is at 100%" in b for b in journal_bodies(project["id"]))
    # A refused press is not a state gesture either: it stays where it was.
    assert db.get_project(project["id"])["stage"] == "review"


def test_the_project_page_says_why_beside_the_button(client):
    db.create_project("Thing", stage="active", slug="thing")
    resets = live_reading(weekly=100.0)
    page = client.get("/project/thing").text
    assert "run-refusal" in page
    assert f"usage at 100% until {resets.strftime('%H:%M UTC')}" in page


def test_the_project_page_says_nothing_when_there_is_room(client):
    db.create_project("Thing", stage="active", slug="thing")
    live_reading(session=50.0)
    assert 'class="small muted run-refusal"' not in client.get("/project/thing").text


def test_add_note_and_run_files_the_note_but_refuses_the_run(client):
    project = db.create_project("Thing", stage="active", slug="thing")
    live_reading(session=100.0)
    resp = client.post(
        "/project/thing/note", data={"note": "do the thing", "then": "run"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "note filed" in resp.text and "at 100%" in resp.text
    assert worker.manual_queue.qsize() == 0
    assert any("do the thing" in b for b in journal_bodies(project["id"]))


def test_an_empty_note_with_run_is_refused_like_the_button(client):
    """An empty box with "and run" is the run button by another door, so a
    full window refuses it with the same reason and queues nothing."""
    project = db.create_project("Thing", stage="review", slug="thing")
    resets = live_reading(session=100.0)
    resp = client.post(
        "/project/thing/note", data={"note": "", "then": "run"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "at 100%" in resp.text and resets.strftime("%H:%M UTC") in resp.text
    assert worker.manual_queue.qsize() == 0
    assert db.get_project(project["id"])["stage"] == "review"


def test_add_note_and_run_ignores_the_backoff(client):
    db.create_project("Thing", stage="active", slug="thing")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    db.set_setting("backoff_until", later.isoformat(timespec="seconds"))
    client.post(
        "/project/thing/note", data={"note": "go", "then": "run"}, follow_redirects=False,
    )
    assert worker.manual_queue.qsize() == 1


@pytest.mark.asyncio
async def test_run_now_hands_the_refusal_back_for_telegram(temp_data_dir):
    project = db.create_project("Thing", stage="active", slug="thing")
    live_reading(session=100.0)
    refused = await worker.run_now(project, via=" via Telegram")
    assert refused is not None and "at 100%" in refused.message
    assert worker.manual_queue.qsize() == 0


# --- an expired login is not a usage limit ----------------------------------

WES_WM = "Failed to authenticate: this login reached its time limit and cannot be renewed"


def test_the_wes_wm_message_reads_as_an_auth_failure():
    assert cliauth.looks_like_auth_failure(WES_WM)
    # ...and it is exactly what the usage matcher used to take for a limit,
    # which is why the auth check has to win.
    assert agent_runner._looks_rate_limited(WES_WM)


def test_a_real_usage_limit_is_not_an_auth_failure():
    assert not cliauth.looks_like_auth_failure("You've hit your session limit · resets 7:30pm (UTC)")


@pytest.mark.asyncio
async def test_an_auth_failure_is_not_rate_limited_and_is_recorded(
    temp_data_dir, tmp_path, fake_claude  # noqa: F811
):
    fake_claude(_emit([{"type": "result", "is_error": True, "result": WES_WM}]))
    result = await agent_runner.run_claude("prompt", tmp_path / "ws", "opus", timeout_min=1)
    assert result.ok is False
    assert result.auth_failed is True
    assert result.is_rate_limited is False
    assert cliauth.expired()


@pytest.mark.asyncio
async def test_a_successful_run_clears_the_expired_login(
    temp_data_dir, tmp_path, fake_claude  # noqa: F811
):
    cliauth.note_failure(WES_WM)
    fake_claude(_emit([{"type": "result", "is_error": False, "result": "done",
                        "session_id": "s", "num_turns": 1}]))
    await agent_runner.run_claude("prompt", tmp_path / "ws", "opus", timeout_min=1)
    assert not cliauth.expired()


def test_the_dashboard_says_the_login_expired_not_backing_off(client):
    cliauth.note_failure(WES_WM)
    page = client.get("/").text
    assert "Claude CLI login expired - run `claude auth login`" in page
    assert 'class="cli-auth-expired"' in page
    assert "backing off" not in page
    assert "login expired" in worker.idle_reason()


def test_the_login_hold_is_thirty_minutes_from_the_last_failure(temp_data_dir):
    now = datetime.now(timezone.utc)
    cliauth.note_failure("x", now=now - timedelta(minutes=29))
    assert cliauth.hold_seconds(now) > 0
    cliauth.note_failure("x", now=now - timedelta(minutes=31))
    assert cliauth.hold_seconds(now) == 0
    # The banner stays until a run gets through, hold or no hold.
    assert cliauth.expired()


# --- the reflect is not retried every minute --------------------------------


def _reflect_due(monkeypatch):
    monkeypatch.setattr(worker.daycycle, "reset_hour", lambda: 5)
    monkeypatch.setattr(
        worker.daycycle, "local_now", lambda: datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(worker.db, "is_run_running", lambda: False)
    monkeypatch.setattr(worker, "memory_leased", lambda: False)


def test_a_failed_reflect_is_not_retried_within_the_hour(temp_data_dir, monkeypatch):
    """wes-wm, 2026-12-15: a reflect a minute (runs 8869-8887+), because the
    failures that do not stamp the day were retried on every tick."""
    _reflect_due(monkeypatch)
    started: list[bool] = []

    async def fake_reflect():
        started.append(True)

    monkeypatch.setattr(worker, "run_reflect", fake_reflect)

    async def drive():
        await worker._maybe_reflect()
        await asyncio.sleep(0)
        worker._inflight.clear()  # it finished without stamping the day
        await worker._maybe_reflect()
        await asyncio.sleep(0)

    asyncio.run(drive())
    assert started == [True]


def test_a_reflect_is_retried_after_the_hour(temp_data_dir, monkeypatch):
    _reflect_due(monkeypatch)
    started: list[bool] = []

    async def fake_reflect():
        started.append(True)

    monkeypatch.setattr(worker, "run_reflect", fake_reflect)
    long_ago = datetime.now(timezone.utc) - timedelta(minutes=worker.REFLECT_RETRY_MIN + 1)
    db.set_setting(worker.REFLECT_ATTEMPT_KEY, long_ago.isoformat(timespec="seconds"))

    async def drive():
        await worker._maybe_reflect()
        await asyncio.sleep(0)

    asyncio.run(drive())
    assert started == [True]
