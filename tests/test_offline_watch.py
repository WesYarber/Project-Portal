"""The offline overlay tells a restarting portal from a phone waking up.

Wes, 2026-12-01, on the iPhone home-screen app:

    "every time I close it and put it in the background and come back to it,
    it says that it's offline and shows the offline pop-up, ASCII art, even
    though I know the server is not offline. When I close it out of background
    and reopen it, it works fine."

The server was never down. A resumed iOS web app fails its first fetches at
once while its network (and the Tailscale tunnel) comes back, and a fetch
issued on a connection the OS put to sleep can hang rather than fail. The old
watcher in app.js counted two quick misses as an outage, never timed a probe
out, and reloaded the page the moment anything answered.

Every claim here is about time and ordering, so the watcher is run for real
under bun (tests/js/offline_watch.mjs) against a stub DOM and a clock the
harness owns. The server half - the boot id the comparison depends on - is
checked against the real app.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import live
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "app" / "static" / "app.js"


@pytest.fixture(scope="module")
def ran():
    bun = shutil.which("bun")
    if not bun:
        pytest.skip("bun is not on PATH")
    harness = Path(__file__).parent / "js" / "offline_watch.mjs"
    out = subprocess.run(
        [bun, str(harness), str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# --------------------------------------------------------------------------
# The healthy case, which is almost every second of every page's life
# --------------------------------------------------------------------------

def test_a_healthy_server_is_probed_slowly_and_shows_nothing(ran):
    s = ran["steady"]
    assert s["overlayShownEver"] is False
    assert s["reloads"] == 0
    assert s["armed"] == [3000]
    # One probe per idle interval, no pile-up.
    assert s["fetches"] == 10


# --------------------------------------------------------------------------
# What counts as an outage
# --------------------------------------------------------------------------

def test_two_quick_misses_are_not_an_outage_but_five_seconds_of_them_are(ran):
    quick = ran["outage"]["afterQuickMisses"]
    # Three misses inside 1.2 seconds: the old rule showed the art on the second.
    assert quick["fetches"] >= 3
    assert quick["overlayHidden"] is True
    # It did start probing hard, so a real return is noticed fast.
    assert quick["armed"] == [500]
    later = ran["outage"]["afterFiveSeconds"]
    assert later["overlayHidden"] is False
    assert later["detail"].startswith("offline for ")
    assert "retrying" in later["detail"]


# --------------------------------------------------------------------------
# What happens when the server answers again
# --------------------------------------------------------------------------

def test_a_restart_reloads_the_page_once(ran):
    r = ran["restart"]
    assert r["whileDown"]["overlayHidden"] is False
    assert r["afterBack"]["reloads"] == 1


def test_the_same_server_answering_again_hides_the_art_and_does_not_reload(ran):
    s = ran["sameBoot"]
    assert s["whileDown"]["overlayHidden"] is False
    assert s["afterBack"]["overlayHidden"] is True
    assert s["afterBack"]["reloads"] == 0
    # Back to the idle cadence, and it stays hidden.
    assert s["afterBack"]["armed"] == [3000]
    assert s["later"]["overlayHidden"] is True
    assert s["later"]["reloads"] == 0


def test_a_server_with_no_boot_header_keeps_the_old_rule_and_reloads(ran):
    # A portal from before the header: any gap might have been a restart.
    assert ran["noHeader"]["reloads"] == 1


# --------------------------------------------------------------------------
# The phone coming back from the background - Wes's report
# --------------------------------------------------------------------------

def test_a_hidden_page_never_probes(ran):
    assert ran["resume"]["fetchesWhileHidden"] == 0


def test_a_resumed_phone_whose_network_takes_a_moment_sees_no_art_and_no_reload(ran):
    r = ran["resume"]
    assert r["atTwoSeconds"]["overlayShownEver"] is False
    assert r["atSixSeconds"]["overlayShownEver"] is False
    assert r["atSixSeconds"]["reloads"] == 0
    # And it settled back to the idle cadence once the server answered.
    assert r["atSixSeconds"]["armed"] == [3000]


def test_a_probe_that_hangs_is_aborted_and_only_one_is_in_flight_at_a_time(ran):
    r = ran["resume"]
    assert r["firstProbeAborted"] is True
    assert r["maxInflight"] == 1
    # The hung probe held the line for its timeout; nothing was piled on it.
    assert r["atTwoSeconds"]["fetches"] == r["justAfterResume"]["fetches"]


def test_a_run_of_hung_probes_never_piles_up(ran):
    # The case the guard exists for: on the 500ms cadence with every probe
    # hanging, the old code added a pending request every half second until
    # the browser ran out of connection slots - and then nothing could answer.
    h = ran["hangingProbes"]
    assert h["maxInflight"] == 1
    assert h["aborted"] >= 2
    # Wes's second report: nineteen seconds of a dead connection after a
    # resume is the phone, not the portal, and shows nothing at all...
    assert h["whileHanging"]["overlayShownEver"] is False
    # ...and the same server answering again leaves the page where it was.
    assert h["afterBack"]["overlayShownEver"] is False
    assert h["afterBack"]["reloads"] == 0
    assert h["afterBack"]["armed"] == [3000]


def test_a_resume_into_a_real_outage_still_shows_the_art_after_the_grace(ran):
    r = ran["resumeIntoOutage"]
    # Eight seconds in: past the five a watched page waits, inside the grace.
    assert r["early"]["overlayShownEver"] is False
    assert r["later"]["overlayHidden"] is False


def test_a_freeze_with_no_visibility_event_is_still_a_resume(ran):
    # The miss counted just before the freeze is two minutes old on resume;
    # without the clock-gap check that read as a two-minute outage at once.
    f = ran["frozenNoEvent"]
    assert f["whileReconnecting"]["overlayShownEver"] is False
    assert f["afterBack"]["overlayShownEver"] is False
    assert f["afterBack"]["reloads"] == 0
    assert f["afterBack"]["armed"] == [3000]


def test_a_page_restored_from_the_back_forward_cache_gets_the_grace(ran):
    p = ran["pageshow"]
    # Twelve seconds of misses after a pageshow: inside the grace.
    assert p["overlayShownEver"] is False


def test_a_device_that_reports_itself_offline_never_shows_the_art(ran):
    d = ran["deviceOffline"]
    assert d["offline"]["overlayShownEver"] is False
    assert d["onlineAgain"]["overlayHidden"] is False


def test_a_restart_while_the_phone_slept_reloads_without_the_art(ran):
    r = ran["restartedWhileAsleep"]
    assert r["overlayShownEver"] is False
    assert r["reloads"] == 1


def test_misses_counted_before_the_page_was_hidden_do_not_carry_over(ran):
    s = ran["staleMisses"]
    assert s["overlayShownEver"] is False
    assert s["reloads"] == 0
    assert s["armed"] == [3000]


# --------------------------------------------------------------------------
# The server half: the boot id on both ends of the comparison
# --------------------------------------------------------------------------

def test_ping_carries_the_boot_id_and_keeps_its_body():
    with TestClient(app) as client:
        resp = client.get("/api/ping")
    assert resp.status_code == 200
    # Deploy scripts grep for exactly this.
    assert resp.text == "pong"
    assert resp.headers["X-Portal-Boot"] == live.BOOT_ID


def test_every_page_is_stamped_with_the_boot_id_it_was_rendered_under():
    with TestClient(app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert f'<meta name="portal-boot" content="{live.BOOT_ID}">' in resp.text
