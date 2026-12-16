"""The write guardrail on Gemini runs (todo #1562).

Google's Antigravity CLI takes no hooks per session, so the guard is a
portal-owned plugin in its global config whose PreToolUse hook is the portal's
own relay in `--agy` mode, told where to post by the run's environment. These
tests pin the four pieces: the translation of the CLI's payload onto the Claude
rules (`hookguard.from_agy`), the relay's agy mode, the plugin file, and the
worker and runner wiring. Payload shapes are the ones agy 1.5.31 sent a real
hook on 2026-12-16 (run_command / write_file / edit_file / read_file, args in
PascalCase, the session's `cwd` beside them).
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import agent_runner, config, db, gemini, hookguard, hookrelay, worker

from tests.test_gemini import PRELUDE, sign_in  # noqa: F401 - the stub CLI's shared prelude
from tests.test_hookguard import portal_layout  # noqa: F401 - fixture


def _agy(name, args, cwd):
    """A PreToolUse payload as agy sends it."""
    return {
        "conversationId": "c-1",
        "cwd": str(cwd),
        "hookEventName": "PreToolUse",
        "stepIdx": 2,
        "toolCall": {"id": "call_1", "name": name, "args": args},
        "workspacePaths": [str(cwd)],
    }


# --- the translation ------------------------------------------------------------

def test_the_measured_tools_map_onto_their_claude_rules(tmp_path):
    cases = {
        "run_command": ({"CommandLine": "ls -la"}, "Bash", {"command": "ls -la"}),
        "write_file": ({"Path": "/w/a.txt", "Content": "x", "Overwrite": True}, "Write", {"file_path": "/w/a.txt"}),
        "edit_file": ({"Path": "/w/a.txt", "Target": "a", "Replacement": "b"}, "Edit", {"file_path": "/w/a.txt"}),
        "read_file": ({"Path": "/w/a.txt"}, "Read", {"file_path": "/w/a.txt"}),
    }
    for name, (args, tool, tool_input) in cases.items():
        out = hookguard.from_agy(_agy(name, args, tmp_path))
        assert out == {"tool_name": tool, "tool_input": tool_input, "cwd": str(tmp_path)}, name


def test_a_command_is_judged_from_its_own_cwd_when_it_names_one(tmp_path):
    out = hookguard.from_agy(_agy("run_command", {"CommandLine": "ls", "Cwd": "/elsewhere"}, tmp_path))
    assert out["cwd"] == "/elsewhere"


def test_an_unknown_tool_that_writes_is_judged_as_a_write():
    out = hookguard.from_agy(_agy("delete_file", {"TargetFile": "/w/x"}, "/w"))
    assert out["tool_name"] == "Write" and out["tool_input"] == {"file_path": "/w/x"}


def test_an_unknown_tool_that_only_reads_keeps_its_name():
    out = hookguard.from_agy(_agy("list_dir", {"DirectoryPath": "/w"}, "/w"))
    assert out["tool_name"] == "list_dir" and out["tool_input"] == {}


def test_a_payload_without_a_tool_call_translates_to_nothing():
    assert hookguard.from_agy({"toolCall": "junk"}) == {}
    assert hookguard.from_agy({}) == {}


# --- the decision, through the endpoint the hook posts to ------------------------

@pytest.fixture
def client(temp_data_dir):
    from app import main

    return TestClient(main.app)


def _token(url: str) -> str:
    return url.rsplit("token=", 1)[1]


def test_begin_gemini_registers_a_guard_only_scope_and_returns_its_url(portal_layout):
    url = hookguard.begin_gemini(41, [portal_layout["own"]])
    try:
        assert url.startswith(f"http://127.0.0.1:{config.PORT}/hooks/pre-tool?run=41&token=")
        assert hookguard.authorized(41, _token(url))
        scope = hookguard._SCOPES[41]  # noqa: SLF001
        assert scope.allowed == [Path(portal_layout["own"]).resolve()]
        # Nothing the CLI cannot carry: no nudge to expect, no pause to offer.
        assert not scope.report_expected and not scope.audit and not hookguard.hears_midrun(41)
    finally:
        hookguard.end(41)
    assert not hookguard.authorized(41, _token(url))


def test_a_gemini_guard_survives_a_portal_restart_mid_run(portal_layout):
    """The scope is written onto the run's row, so the process that adopts a
    still-running Gemini run after a restart keeps denying for it."""
    project = db.create_project("Game", stage="active", slug="my-game")
    run_id = db.create_run(project["id"], "build", "gemini-neon")
    url = hookguard.begin_gemini(run_id, [portal_layout["own"]])
    try:
        hookguard._SCOPES.clear()  # noqa: SLF001 - what a restart leaves behind
        payload = _agy("write_file", {"Path": str(portal_layout["other"] / "x")}, portal_layout["own"])
        assert hookguard.decide(run_id, _token(url), payload)[0] == "deny"
    finally:
        hookguard.end(run_id)


def test_a_gemini_write_into_another_workspace_is_denied_and_recorded(portal_layout, client):
    project = db.create_project("Game", stage="active", slug="my-game")
    run_id = db.create_run(project["id"], "build", "gemini-neon")
    url = hookguard.begin_gemini(run_id, [portal_layout["own"]])
    try:
        target = portal_layout["other"] / "x.txt"
        body = client.post(url.split(str(config.PORT), 1)[1],
                           json=_agy("write_file", {"Path": str(target)}, portal_layout["own"])).json()
        assert body["decision"] == "deny" and str(target) in body["reason"]
        assert db.count_hook_events(run_id, "pre_tool_use", "deny") == 1

        own = portal_layout["own"] / "x.txt"
        body = client.post(url.split(str(config.PORT), 1)[1],
                           json=_agy("write_file", {"Path": str(own)}, portal_layout["own"])).json()
        assert body["decision"] == "allow"
    finally:
        hookguard.end(run_id)


def test_a_gemini_command_naming_the_database_is_denied(portal_layout):
    url = hookguard.begin_gemini(42, [portal_layout["own"]])
    try:
        payload = _agy("run_command", {"CommandLine": "sqlite3 ../../portal.db .dump"}, portal_layout["own"])
        decision, reason = hookguard.decide(42, _token(url), payload)
        assert decision == "deny" and "portal.db" in reason
        safe = _agy("run_command", {"CommandLine": "python3 -m pytest -q"}, portal_layout["own"])
        assert hookguard.decide(42, _token(url), safe) == ("allow", "")
    finally:
        hookguard.end(42)


# --- the relay in agy mode ---------------------------------------------------------

class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _relay(monkeypatch, capsys, env_url, answer):
    calls = []

    def fake_urlopen(req, timeout=5):
        calls.append(req.full_url)
        return _Resp(json.dumps(answer).encode())

    monkeypatch.setattr(sys, "argv", ["hookrelay.py", "--agy"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_agy("run_command", {"CommandLine": "ls"}, "/w"))))
    if env_url is None:
        monkeypatch.delenv(hookrelay.AGY_URL_ENV, raising=False)
    else:
        monkeypatch.setenv(hookrelay.AGY_URL_ENV, env_url)
    monkeypatch.setattr(hookrelay.urllib.request, "urlopen", fake_urlopen)
    assert hookrelay.main() == 0
    return calls, capsys.readouterr().out.strip()


def test_the_relay_and_the_cli_agree_on_the_variable():
    assert hookrelay.AGY_URL_ENV == gemini.GUARD_ENV


def test_the_relay_speaks_the_clis_flat_deny(monkeypatch, capsys):
    calls, out = _relay(monkeypatch, capsys, "http://127.0.0.1:1/hooks/pre-tool?run=1&token=t",
                        {"decision": "deny", "reason": "not yours"})
    assert calls == ["http://127.0.0.1:1/hooks/pre-tool?run=1&token=t"]
    assert json.loads(out) == {"decision": "deny", "reason": "not yours"}


def test_the_relay_prints_nothing_for_an_allow(monkeypatch, capsys):
    _, out = _relay(monkeypatch, capsys, "http://127.0.0.1:1/x", {"decision": "allow", "reason": ""})
    assert out == ""


def test_a_session_the_portal_did_not_start_is_never_posted(monkeypatch, capsys):
    """The plugin is global, so Wes's own `agy` in a terminal runs it too."""
    calls, out = _relay(monkeypatch, capsys, None, {"decision": "deny"})
    assert calls == [] and out == ""


# --- the plugin file ---------------------------------------------------------------

@pytest.fixture
def agy_config(tmp_path, monkeypatch):
    root = tmp_path / "agy-config"
    monkeypatch.setattr(gemini, "config_root", lambda: root)
    return root / "plugins" / gemini.GUARD_PLUGIN


def test_the_plugin_installs_a_pre_tool_hook_running_this_relay(agy_config):
    assert gemini.ensure_guard_plugin()
    assert json.loads((agy_config / "plugin.json").read_text())["name"] == gemini.GUARD_PLUGIN
    hooks = json.loads((agy_config / "hooks.json").read_text())
    (group,) = hooks["portal-guard"]["PreToolUse"]
    assert group["matcher"] == "*"
    command = group["hooks"][0]["command"]
    relay = Path(config.APP_ROOT).resolve() / "app" / "hookrelay.py"
    assert relay.is_file()
    assert command == f"'{sys.executable}' '{relay}' --agy"


def test_the_plugin_is_left_alone_when_current_and_rewritten_when_stale(agy_config):
    assert gemini.ensure_guard_plugin()
    hooks = agy_config / "hooks.json"
    before = hooks.stat().st_mtime_ns
    assert gemini.ensure_guard_plugin()
    assert hooks.stat().st_mtime_ns == before
    hooks.write_text("{}")
    assert gemini.ensure_guard_plugin()
    assert hooks.read_text() == gemini.guard_plugin_files()["hooks.json"]


def test_a_plugin_that_cannot_be_written_fails_open(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(gemini, "config_root", lambda: blocker)
    assert gemini.ensure_guard_plugin() is False


def test_the_environment_carries_this_runs_url_and_never_an_inherited_one():
    assert gemini.spawn_env({"PATH": "/bin"}, "http://u")[gemini.GUARD_ENV] == "http://u"
    assert gemini.GUARD_ENV not in gemini.spawn_env({gemini.GUARD_ENV: "http://stale"})


# --- the wiring ----------------------------------------------------------------------

def test_the_worker_guards_a_gemini_project_run(portal_layout):
    project = db.create_project("Game", stage="active", slug="my-game")
    url = worker._gemini_guard_url(51, project)  # noqa: SLF001
    try:
        assert url and "run=51" in url
        assert Path(portal_layout["own"]).resolve() in hookguard._SCOPES[51].allowed  # noqa: SLF001
    finally:
        hookguard.end(51)


def test_the_worker_leaves_the_meta_project_and_a_disabled_guard_unguarded(portal_layout):
    meta = db.create_project("Portal", stage="active", slug=config.META_PROJECT_SLUG)
    assert worker._gemini_guard_url(52, meta) is None  # noqa: SLF001
    assert worker._gemini_guard_url(53, None) is None  # noqa: SLF001
    db.set_setting("hook_guardrails", "0")
    project = db.create_project("Game", stage="active", slug="my-game")
    assert worker._gemini_guard_url(54, project) is None  # noqa: SLF001
    assert 52 not in hookguard._SCOPES and 54 not in hookguard._SCOPES  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_guarded_run_installs_the_plugin_and_hands_the_cli_its_url(tmp_path, agy_config):
    script = gemini.binary()
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(PRELUDE + 'cat > /dev/null\necho "$PORTAL_GUARD_URL" > "$PWD/guard.seen"\n'
                      'echo \'{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\'\n')
    script.chmod(0o755)
    sign_in()
    ws = tmp_path / "ws"
    await agent_runner.run_claude("p", ws, "gemini-neon", timeout_min=1, guard_url="http://guard")
    assert (ws / "guard.seen").read_text().strip() == "http://guard"
    assert (agy_config / "hooks.json").is_file()


@pytest.mark.asyncio
async def test_an_unguarded_run_writes_no_plugin(tmp_path, agy_config):
    script = gemini.binary()
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(PRELUDE + 'cat > /dev/null\necho "[$PORTAL_GUARD_URL]" > "$PWD/guard.seen"\n'
                      'echo \'{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\'\n')
    script.chmod(0o755)
    sign_in()
    ws = tmp_path / "ws"
    await agent_runner.run_claude("p", ws, "gemini-neon", timeout_min=1)
    assert (ws / "guard.seen").read_text().strip() == "[]"
    assert not agy_config.exists()
