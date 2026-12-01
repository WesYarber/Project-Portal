"""The portal runs `claude update` itself when a model pin is waiting on it.

Wes, 2026-12-01: "I have it saying Fable 5.2, but in the log it says 5.1."

The adoption of Fable 5.2 on 2026-11-10 was gated - this machine's CLI was
2.1.280 and the id needed 2.1.290 - and for three weeks the only thing the
portal did about a gate was ask him to run `claude update`. His standing answer
on models is "always adopt, no need to ask", so a gate is now something the
daily model check closes by itself: it runs the update, re-reads the version,
and the existing cleared-gate announcement says the model is live and that the
portal ran the update.

The subprocess behind the update (`cliupdate._spawn`) is stubbed throughout,
and tests/conftest.py turns the daily check's hook off for every other test: a
real `claude update` downloads a couple of hundred megabytes and would change
the CLI under the whole suite. The tests here that exercise the hook restore
the real one and stub the subprocess themselves.
"""
from __future__ import annotations

import asyncio
import subprocess

from app import cliupdate, config, db, modeladopt, modelwatch, notify

# Bound at import, before the autouse fixture replaces it on the module.
_REAL_UPDATE_IF_GATED = cliupdate.update_if_gated


class _Proc:
    def __init__(self, rc: int, out: str = "", err: str = ""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _stub_cli(monkeypatch, before: str, after: str, proc=None, raises=None):
    """A CLI that reads `before` until the update has run, `after` afterwards -
    the same way the real one only changes once the link is repointed."""
    calls: list[list[str]] = []
    monkeypatch.setattr(config, "_cli_version_cache", before, raising=False)
    monkeypatch.setattr(config, "cli_version", lambda: config._cli_version_cache)

    def refresh():
        if calls:
            config._cli_version_cache = after
        return config._cli_version_cache

    monkeypatch.setattr(config, "refresh_cli_version", refresh)

    def spawn(timeout):
        calls.append(["claude", "update"])
        if raises is not None:
            raise raises
        return proc or _Proc(0, f"Successfully updated from {before} to version {after}")

    monkeypatch.setattr(cliupdate, "_spawn", spawn)
    monkeypatch.setattr(cliupdate, "update_if_gated", _REAL_UPDATE_IF_GATED)
    return calls


# --------------------------------------------------------------------------
# run_update: one subprocess, the outcome read from the version, never raises
# --------------------------------------------------------------------------

def test_a_successful_update_is_reported_with_both_versions_and_remembered(monkeypatch):
    calls = _stub_cli(monkeypatch, "2.1.280", "2.1.333")
    result = cliupdate.run_update()
    assert calls == [["claude", "update"]]
    assert result["ok"] is True
    assert result["changed"] is True
    assert (result["before"], result["after"]) == ("2.1.280", "2.1.333")
    assert "Successfully updated" in result["output"]
    assert result["error"] == ""
    # The settings page reads this back.
    last = cliupdate.last_attempt()
    assert last["after"] == "2.1.333" and last["changed"] is True and last["at"]


def test_an_update_that_exits_nonzero_is_not_ok_and_names_the_exit_code(monkeypatch):
    _stub_cli(monkeypatch, "2.1.280", "2.1.280", proc=_Proc(1, "", "network is unreachable"))
    result = cliupdate.run_update()
    assert result["ok"] is False
    assert result["changed"] is False
    assert "exited 1" in result["error"]
    assert "network is unreachable" in result["output"]


def test_an_update_that_already_was_current_is_ok_but_unchanged(monkeypatch):
    _stub_cli(monkeypatch, "2.1.333", "2.1.333", proc=_Proc(0, "Claude Code is already at the latest version"))
    result = cliupdate.run_update()
    assert result["ok"] is True
    assert result["changed"] is False
    assert result["error"] == ""


def test_a_timeout_is_an_error_not_an_exception(monkeypatch):
    _stub_cli(monkeypatch, "2.1.280", "2.1.280",
              raises=subprocess.TimeoutExpired(["claude", "update"], 900))
    result = cliupdate.run_update(timeout=900)
    assert result["ok"] is False
    assert "900s" in result["error"]


def test_no_cli_on_path_is_an_error_not_an_exception(monkeypatch):
    _stub_cli(monkeypatch, "2.1.280", "2.1.280", raises=FileNotFoundError("claude"))
    result = cliupdate.run_update()
    assert result["ok"] is False
    assert "no `claude` on PATH" in result["error"]


def test_the_version_is_re_read_even_when_the_subprocess_failed(monkeypatch):
    # A partial failure that still repointed the link opens the gate; the
    # result must say what is installed NOW, not what the attempt deserved.
    _stub_cli(monkeypatch, "2.1.280", "2.1.333", proc=_Proc(1, "", "post-install hook failed"))
    result = cliupdate.run_update()
    assert result["ok"] is False
    assert result["changed"] is True
    assert result["after"] == "2.1.333"


def test_last_attempt_is_an_empty_dict_when_nothing_ran_or_the_record_is_garbage():
    assert cliupdate.last_attempt() == {}
    db.set_setting(cliupdate.LAST_KEY, "not json")
    assert cliupdate.last_attempt() == {}
    db.set_setting(cliupdate.LAST_KEY, "[1, 2]")
    assert cliupdate.last_attempt() == {}


# --------------------------------------------------------------------------
# update_if_gated: only when a pin is waiting, only when the switch is on
# --------------------------------------------------------------------------

def test_nothing_runs_when_no_pin_is_gated(monkeypatch):
    calls = _stub_cli(monkeypatch, "99.0.0", "99.0.0")
    assert cliupdate.update_if_gated() is None
    assert calls == []


def test_nothing_runs_when_the_switch_is_off(monkeypatch):
    calls = _stub_cli(monkeypatch, "2.1.258", "2.1.280")
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    assert config.degraded_models(), "the fixture must leave a pin gated"
    db.set_setting(cliupdate.SETTING_ENABLED, "0")
    assert cliupdate.update_if_gated() is None
    assert calls == []


def test_the_switch_is_on_unless_switched_off():
    assert cliupdate.enabled() is True
    db.set_setting(cliupdate.SETTING_ENABLED, "0")
    assert cliupdate.enabled() is False
    db.set_setting(cliupdate.SETTING_ENABLED, "1")
    assert cliupdate.enabled() is True


def test_a_gated_pin_runs_the_update_and_the_gate_opens(monkeypatch):
    calls = _stub_cli(monkeypatch, "2.1.258", "2.1.280")
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    assert config.cli_model("opus") == "opus"  # held back
    result = cliupdate.update_if_gated()
    assert calls == [["claude", "update"]]
    assert result and result["changed"] is True
    # The spawn boundary sees the new version without a restart.
    assert config.cli_model("opus") == "claude-opus-5-5"
    assert config.degraded_models() == []


# --------------------------------------------------------------------------
# The daily check: gate found, update run, model announced live - one pass
# --------------------------------------------------------------------------

def _quiet_check(monkeypatch, sent: list):
    monkeypatch.setattr(modelwatch, "check",
                        lambda *a, **k: {"ok": True, "seeded": False, "new": [], "error": ""})

    async def fake_notify(title, message, **kw):
        sent.append((title, message))

    monkeypatch.setattr(notify, "notify", fake_notify)


def test_run_check_closes_a_gate_it_finds_and_says_the_portal_ran_the_update(monkeypatch):
    calls = _stub_cli(monkeypatch, "2.1.258", "2.1.280")
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    assert modeladopt.gated() == {"opus": "claude-opus-5-5"}
    sent: list = []
    _quiet_check(monkeypatch, sent)

    result = asyncio.run(modelwatch.run_check())

    assert calls == [["claude", "update"]]
    assert result["cli_update"]["changed"] is True
    assert [t for t, _ in sent] == ["Opus 5.5 is live"]
    body = sent[0][1]
    assert "The portal ran `claude update`" in body
    assert "2.1.258 -> 2.1.280" in body
    assert "claude-opus-5-5" in body
    assert modeladopt.gated() == {}


def test_run_check_leaves_the_gate_when_the_update_does_not_help(monkeypatch):
    # The newest CLI on offer is still too old: no announcement, gate kept,
    # tried again tomorrow.
    calls = _stub_cli(monkeypatch, "2.1.258", "2.1.270")
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    sent: list = []
    _quiet_check(monkeypatch, sent)

    result = asyncio.run(modelwatch.run_check())

    assert calls == [["claude", "update"]]
    assert result["cli_update"]["changed"] is True
    assert sent == []
    assert modeladopt.gated() == {"opus": "claude-opus-5-5"}
    assert config.cli_model("opus") == "opus"


def test_run_check_does_not_touch_the_cli_when_the_switch_is_off(monkeypatch):
    calls = _stub_cli(monkeypatch, "2.1.258", "2.1.280")
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    db.set_setting(cliupdate.SETTING_ENABLED, "0")
    sent: list = []
    _quiet_check(monkeypatch, sent)

    result = asyncio.run(modelwatch.run_check())

    assert calls == []
    assert result["cli_update"] is None
    assert sent == []
    assert modeladopt.gated() == {"opus": "claude-opus-5-5"}


def test_run_check_survives_an_updater_that_blows_up(monkeypatch):
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    monkeypatch.setattr(config, "_cli_version_cache", "2.1.258", raising=False)

    def boom():
        raise RuntimeError("disk full")

    monkeypatch.setattr(cliupdate, "update_if_gated", boom)
    sent: list = []
    _quiet_check(monkeypatch, sent)
    result = asyncio.run(modelwatch.run_check())
    assert result["ok"] is True
    assert result["cli_update"] is None


def test_a_gate_opened_by_somebody_else_is_announced_the_old_way(monkeypatch):
    # Wes ran `claude update` by hand between checks: nothing was gated when
    # the updater looked, so the announcement does not credit the portal.
    modeladopt.record("opus", "claude-opus-5-5", "2.1.280", label="Opus 5.5")
    monkeypatch.setattr(config, "_cli_version_cache", "2.1.280", raising=False)
    sent: list = []
    _quiet_check(monkeypatch, sent)
    calls: list = []
    monkeypatch.setattr(cliupdate, "_spawn", lambda timeout: calls.append(1) or _Proc(0))
    monkeypatch.setattr(cliupdate, "update_if_gated", _REAL_UPDATE_IF_GATED)
    asyncio.run(modelwatch.run_check())
    assert calls == []
    assert [t for t, _ in sent] == ["Opus 5.5 is live"]
    assert "new enough now" in sent[0][1]


# --------------------------------------------------------------------------
# The wording of the gate itself follows the switch
# --------------------------------------------------------------------------

def test_a_gated_adoption_promises_the_portal_will_run_the_update_when_it_will(monkeypatch):
    monkeypatch.setattr(config, "_cli_version_cache", "2.1.280", raising=False)
    model = {"id": "claude-fable-5-2", "display_name": "Claude Fable 5.2", "created_at": "2026-11-09T18:30:00Z"}
    verdict = {"adopted": True, "gated": True, "required_cli": "2.1.290"}
    _, body = modelwatch.announcement(model, verdict)
    assert "the portal runs `claude update` for you" in body
    assert "2.1.280" in body and "2.1.290" in body

    db.set_setting(cliupdate.SETTING_ENABLED, "0")
    _, body = modelwatch.announcement(model, verdict)
    assert "the portal runs" not in body
    assert "`claude update` runs here" in body


def test_a_withheld_pin_notice_follows_the_switch_too(monkeypatch):
    monkeypatch.setattr(config, "_cli_version_cache", "2.1.280", raising=False)
    row = {"alias": "fable", "model_id": "claude-fable-5-2", "label": "Fable 5.2", "required_cli": "2.1.290"}
    title, body = modelwatch.gate_announcement(row)
    assert title == "Fable 5.2 is not the model your runs are using"
    assert "the portal runs `claude update` for you" in body
    db.set_setting(cliupdate.SETTING_ENABLED, "0")
    _, body = modelwatch.gate_announcement(row)
    assert "`claude update` runs here" in body
