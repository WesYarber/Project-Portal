"""Gemini as a second agent (app/gemini.py, app/geminilogin.py).

No test here reaches Google or the real CLI. The runner is driven by a stub
"CLI" that prints the real CLI's stream-json dialect (shapes read out of
gemini-cli 0.74.0), and the sign-in by a stub that talks on the terminal the
way the real one does: a link, a prompt, and a credentials file on a good code.
What only a signed-in account can prove - that Google accepts a real code and a
real run completes - is not claimed by anything in this file.
"""
from __future__ import annotations

import json
import stat
import textwrap

import pytest
from starlette.testclient import TestClient

from app import agent_runner, cliauth, db, gemini, geminilogin, headroom, main, manualgate


@pytest.fixture
def fake_cli(monkeypatch):
    """Install a stub at the portal's own CLI path, run by /bin/sh for bun."""
    monkeypatch.setattr(gemini, "_bun", lambda: "/bin/sh")

    def install(body: str) -> None:
        script = gemini._script()  # noqa: SLF001
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(textwrap.dedent(body))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    return install


def sign_in() -> None:
    path = gemini.credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"access_token": "a", "refresh_token": "r"}))


STREAM = [
    {"type": "init", "session_id": "g-sess-1", "model": "gemini-3-pro-preview"},
    {"type": "message", "role": "user", "content": "THE WHOLE PROMPT"},
    {"type": "message", "role": "assistant", "content": "Looking at ", "delta": True},
    {"type": "message", "role": "assistant", "content": "the files.", "delta": True},
    {"type": "tool_use", "tool_name": "run_shell_command", "tool_id": "t1", "parameters": {"command": "ls"}},
    {"type": "tool_result", "tool_id": "t1", "status": "success", "output": "a\nb"},
    {"type": "tool_use", "tool_name": "read_file", "tool_id": "t2", "parameters": {"file_path": "nope"}},
    {"type": "tool_result", "tool_id": "t2", "status": "error", "error": {"type": "X", "message": "no such file"}},
    {"type": "message", "role": "assistant", "content": "All done.", "delta": True},
    {"type": "result", "status": "success",
     "stats": {"total_tokens": 1500, "input_tokens": 1200, "output_tokens": 300, "cached": 200}},
]


def emit(events: list[dict]) -> str:
    lines = "\n".join(json.dumps(e) for e in events)
    return f"cat <<'NDJSON'\n{lines}\nNDJSON\n"


def translate(events: list[dict]) -> list[dict]:
    t = gemini.Translator()
    return [out for e in events for out in t.feed(e)]


# ------------------------------------------------------------------ the names

def test_only_the_portals_own_aliases_are_gemini():
    assert gemini.is_gemini("gemini-pro") and gemini.is_gemini("gemini-flash")
    for other in ("opus", "fable", "", None, "gemini-2.5-pro", "pro"):
        assert not gemini.is_gemini(other)
    assert gemini.cli_model("gemini-pro") == "pro"
    assert gemini.cli_model("gemini-auto") == "auto"


# -------------------------------------------------------------- the translator

def test_the_stream_is_retold_in_claudes_shapes():
    out = translate(STREAM)
    assert out[0] == {"type": "system", "subtype": "init", "session_id": "g-sess-1",
                      "model": "gemini-3-pro-preview", "tools": []}
    # Fragments are joined into one message, released by the tool call.
    assert out[1]["message"]["content"] == [{"type": "text", "text": "Looking at the files."}]
    assert out[2]["message"]["content"][0] == {
        "type": "tool_use", "id": "t1", "name": "run_shell_command", "input": {"command": "ls"}}
    assert out[3]["type"] == "user"
    assert out[3]["message"]["content"][0] == {
        "type": "tool_result", "tool_use_id": "t1", "content": "a\nb", "is_error": False}
    failed = out[5]["message"]["content"][0]
    assert failed["is_error"] is True and failed["content"] == "no such file"
    assert out[-2]["message"]["content"][0]["text"] == "All done."
    assert [e["type"] for e in out].count("result") == 1


def test_the_prompt_echo_is_not_passed_on():
    assert "THE WHOLE PROMPT" not in json.dumps(translate(STREAM))


def test_the_result_carries_the_last_thing_said_and_claude_shaped_usage():
    result = translate(STREAM)[-1]
    assert result["is_error"] is False and result["subtype"] == "success"
    assert result["result"] == "All done."
    assert result["session_id"] == "g-sess-1"
    # 1200 in, of which 200 came from cache: Claude's columns keep them apart.
    assert result["usage"] == {"input_tokens": 1000, "output_tokens": 300,
                               "cache_creation_input_tokens": 0, "cache_read_input_tokens": 200}
    assert result["total_cost_usd"] is None
    # two messages and two tool calls
    assert result["num_turns"] == 4


def test_a_failed_result_carries_the_clis_error_not_the_last_message():
    out = translate([
        {"type": "message", "role": "assistant", "content": "Working on it"},
        {"type": "result", "status": "error", "error": {"type": "Q", "message": "Quota exceeded"}, "stats": {}},
    ])
    assert out[-1]["is_error"] is True
    assert out[-1]["subtype"] == "error_during_execution"
    assert out[-1]["result"] == "Quota exceeded"


def test_an_error_event_is_shown_and_backs_a_wordless_failure():
    out = translate([
        {"type": "error", "severity": "warning", "message": "slow down"},
        {"type": "error", "severity": "error", "message": "RESOURCE_EXHAUSTED"},
        {"type": "result", "status": "error", "stats": {}},
    ])
    assert out[0]["message"]["content"][0]["text"] == "[gemini warning] slow down"
    # Only the error-severity line explains the failure; the warning does not.
    assert out[-1]["result"] == "RESOURCE_EXHAUSTED"


def test_a_tool_that_succeeds_in_silence_is_not_given_failure_words():
    out = translate([{"type": "tool_result", "tool_id": "t", "status": "success", "output": ""}])
    assert out[0]["message"]["content"][0] == {
        "type": "tool_result", "tool_use_id": "t", "content": "", "is_error": False}


def test_unknown_events_are_dropped():
    assert translate([{"type": "telemetry", "x": 1}, {"nothing": True}]) == []


# -------------------------------------------------------- install and status

def test_status_walks_missing_then_signed_out_then_ok(fake_cli):
    assert gemini.status()["state"] == "missing"
    assert "not installed" in gemini.unavailable_reason()
    assert gemini.build_cmd("gemini-pro") is None
    fake_cli("exit 0\n")
    assert gemini.status()["state"] == "signed_out"
    assert "not signed in" in gemini.unavailable_reason()
    sign_in()
    assert gemini.status()["state"] == "ok" and gemini.ready()
    assert gemini.unavailable_reason() == ""


def test_a_credentials_file_without_a_refresh_token_is_not_a_login(fake_cli):
    fake_cli("exit 0\n")
    path = gemini.credentials_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"access_token": "short-lived"}))
    assert not gemini.signed_in()
    path.write_text("not json")
    assert not gemini.signed_in()


def test_a_gemini_on_path_is_not_the_portals(monkeypatch, tmp_path):
    """Somebody's own interactive install has its own login; a run must not ride it."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gemini").write_text("#!/bin/sh\n")
    (bindir / "gemini").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    assert not gemini.installed()


def test_the_argv_is_headless_and_carries_no_prompt(fake_cli):
    fake_cli("exit 0\n")
    cmd = gemini.build_cmd("gemini-flash")
    assert cmd[:2] == ["/bin/sh", str(gemini._script())]  # noqa: SLF001
    assert cmd[2:] == ["-m", "flash", "--output-format", "stream-json", "--yolo", "--skip-trust"]


def test_the_environment_cannot_bill_anything_but_the_login():
    env = gemini.spawn_env({
        "PATH": "/bin", "GEMINI_API_KEY": "k", "GOOGLE_API_KEY": "k",
        "GOOGLE_GENAI_USE_VERTEXAI": "true", "GOOGLE_CLOUD_PROJECT": "p",
        "GOOGLE_APPLICATION_CREDENTIALS": "/x.json", "GOOGLE_GEMINI_BASE_URL": "http://x",
    })
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                 "GOOGLE_CLOUD_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GEMINI_BASE_URL"):
        assert name not in env
    assert env["GEMINI_CLI_HOME"] == str(gemini.home_dir())
    assert env["GOOGLE_GENAI_USE_GCA"] == "true"
    assert env["NO_BROWSER"] == "true"
    assert env["PATH"] == "/bin"


def test_ensure_home_pins_the_login_method_and_keeps_everything_else():
    path = gemini._settings_path()  # noqa: SLF001
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ui": {"theme": "x"}, "security": {"auth": {"other": 1}, "keep": True}}))
    gemini.ensure_home()
    settings = json.loads(path.read_text())
    assert settings["security"]["auth"] == {"other": 1, "selectedType": "oauth-personal"}
    assert settings["security"]["keep"] is True and settings["ui"] == {"theme": "x"}


def test_ensure_home_survives_a_corrupt_settings_file():
    path = gemini._settings_path()  # noqa: SLF001
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")
    gemini.ensure_home()
    assert json.loads(path.read_text())["security"]["auth"]["selectedType"] == "oauth-personal"


# ------------------------------------------------------------ which model runs

def _project(model):
    pid = db.create_project("Gem", "d")["id"]
    db.update_project(pid, model=model)
    return db.get_project(pid)


def test_a_project_can_be_put_on_gemini():
    assert agent_runner.resolve_model(_project("gemini-pro")) == "gemini-pro"


def test_the_global_default_cannot_be_gemini():
    """One-off tasks, reflects and follow-ups all run on the global model and
    lean on Claude-only features; a Gemini value there is ignored."""
    db.set_setting("worker_model", "gemini-pro")
    assert not gemini.is_gemini(agent_runner.resolve_model(None))
    assert not gemini.is_gemini(agent_runner.resolve_model(_project(None)))


def test_a_spend_down_does_not_route_a_gemini_project_onto_claude(monkeypatch):
    from app import pacing

    monkeypatch.setattr(pacing, "spending_down", lambda now=None: True)
    assert agent_runner.resolve_model(_project("haiku")) != "haiku"  # the control: Claude is routed
    assert agent_runner.resolve_model(_project("gemini-flash")) == "gemini-flash"


def test_a_full_claude_window_does_not_refuse_a_gemini_run():
    snap = {"ok": True, "windows": [{"key": "five_hour", "label": "session", "percent": 100.0,
                                     "resets_at": "2026-12-16T05:00:00+00:00"}]}
    assert manualgate.refusal("opus", snap) is not None
    assert manualgate.refusal("gemini-pro", snap) is None


# -------------------------------------------------------------------- one run

@pytest.mark.asyncio
async def test_a_run_goes_through_the_cli_and_comes_back_claude_shaped(tmp_path, fake_cli):
    fake_cli(
        'cat > "$PWD/prompt.seen"\n'
        'echo "$@" > "$PWD/argv.seen"\n'
        'echo "$GEMINI_CLI_HOME" > "$PWD/home.seen"\n'
        'mkdir -p .portal && echo \'{"summary": ["built it"]}\' > .portal/report.json\n'
        + emit(STREAM)
    )
    sign_in()
    seen: list[dict] = []
    ws = tmp_path / "ws"
    result = await agent_runner.run_claude(
        "the prompt, on stdin", ws, "gemini-pro", timeout_min=1,
        on_event=lambda event, lines: seen.append(event),
        # Claude-only arguments a worker passes to every run; all dropped.
        json_schema='{"type":"object"}', settings_json='{"hooks":{}}', mcp_config='{}',
        resume_session="abc", max_turns=7,
    )
    assert result.ok
    assert (ws / "prompt.seen").read_text() == "the prompt, on stdin"
    argv = (ws / "argv.seen").read_text()
    assert "-m pro --output-format stream-json --yolo --skip-trust" in argv
    for claude_only in ("json-schema", "settings", "mcp-config", "resume", "max-turns", "hooks"):
        assert claude_only not in argv
    assert (ws / "home.seen").read_text().strip() == str(gemini.home_dir())
    assert result.report == {"summary": ["built it"]} and result.report_source == "file"
    assert result.session_id == "g-sess-1"
    assert result.result_text == "All done."
    assert result.usage["cache_read_input_tokens"] == 200
    assert result.cost_usd is None
    assert [e["type"] for e in seen] == [
        "system", "assistant", "assistant", "user", "assistant", "user", "assistant", "result"]


@pytest.mark.asyncio
async def test_a_run_is_refused_before_spawning_when_the_cli_is_missing(tmp_path):
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert not result.ok
    assert "not installed" in result.result_text and "Settings" in result.result_text


@pytest.mark.asyncio
async def test_a_run_is_refused_before_spawning_when_signed_out(tmp_path, fake_cli):
    fake_cli('touch "$PWD/ran"\n')
    ws = tmp_path / "ws"
    result = await agent_runner.run_claude("p", ws, "gemini-pro", timeout_min=1)
    assert not result.ok and "not signed in" in result.result_text
    assert not (ws / "ran").exists()


@pytest.mark.asyncio
async def test_a_dead_login_mid_flight_is_named_and_leaves_the_claude_login_alone(tmp_path, fake_cli):
    fake_cli('cat > /dev/null\necho "Manual authorization is required" >&2\nexit 41\n')
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert not result.ok
    assert result.result_text.startswith("Gemini is no longer signed in")
    # Not a Claude login failure and not a Claude usage limit: neither hold is armed.
    assert result.auth_failed is False and result.is_rate_limited is False
    assert not cliauth.expired()


@pytest.mark.asyncio
async def test_the_clis_auth_exit_code_is_enough_on_its_own(tmp_path, fake_cli):
    fake_cli('cat > /dev/null\necho "something went wrong" >&2\nexit 41\n')
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert result.result_text.startswith("Gemini is no longer signed in")


@pytest.mark.asyncio
async def test_a_spent_quota_is_named_and_is_not_a_claude_limit(tmp_path, fake_cli):
    fake_cli("cat > /dev/null\n" + emit([
        {"type": "init", "session_id": "s", "model": "m"},
        {"type": "result", "status": "error",
         "error": {"type": "TerminalQuotaError", "message": "You have exhausted your daily quota; rate limit reached"},
         "stats": {}},
    ]) + "exit 1\n")
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert not result.ok
    assert result.result_text.startswith("Gemini's quota for this Google account is used up")
    assert result.is_rate_limited is False


@pytest.mark.asyncio
async def test_any_other_failure_keeps_the_clis_own_words(tmp_path, fake_cli):
    fake_cli('cat > /dev/null\necho "segfault in the flux capacitor" >&2\nexit 1\n')
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert result.result_text == "segfault in the flux capacitor"


@pytest.mark.asyncio
async def test_a_gemini_success_does_not_clear_an_expired_claude_login(tmp_path, fake_cli):
    cliauth.note_failure("login expired")
    assert cliauth.expired()
    fake_cli("cat > /dev/null\n" + emit(STREAM))
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert result.ok
    assert cliauth.expired()


@pytest.mark.asyncio
async def test_a_gemini_run_is_not_measured_against_the_claude_window(tmp_path, fake_cli, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(headroom, "stamp_start", lambda run_id: calls.append("start"))
    monkeypatch.setattr(headroom, "stamp_end", lambda run_id: calls.append("end"))
    fake_cli("cat > /dev/null\n" + emit(STREAM))
    sign_in()
    await agent_runner.run_claude("p", tmp_path / "ws", "gemini-pro", timeout_min=1)
    assert calls == []


# ------------------------------------------------------------------ signing in

# Talks on the terminal the way CLI 0.74.0 does: link, prompt, and on a refused
# code its own failure line and ONE more link before it gives up.
LOGIN_STUB = r'''
ask() {
  printf 'Please visit the following URL to authorize the application:\n\n'
  printf 'https://accounts.google.com/o/oauth2/v2/auth?state=%s&client_id=x\n\n' "$1"
  printf '\033[1mEnter the authorization code: \033[0m'
  read code
}
ask first
if [ "$code" != "good" ]; then
  printf 'Failed to authenticate with authorization code: invalid_grant\n'
  printf '\nFailed to authenticate with user code. Retrying...\n'
  ask second
fi
if [ "$code" = "good" ]; then
  mkdir -p "$GEMINI_CLI_HOME/.gemini"
  echo '{"refresh_token": "r"}' > "$GEMINI_CLI_HOME/.gemini/oauth_creds.json"
  sleep 30
else
  printf 'Failed to authenticate with authorization code: invalid_grant\n'
  exit 1
fi
'''


@pytest.fixture
def login_cli(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    monkeypatch.setattr(geminilogin, "ANSWER_WAIT_SEC", 10.0)
    fake_cli(LOGIN_STUB)
    yield
    geminilogin.cancel()


def test_begin_shows_the_link_the_cli_printed(login_cli):
    result = geminilogin.begin()
    assert result == {"ok": True, "url": "https://accounts.google.com/o/oauth2/v2/auth?state=first&client_id=x"}
    assert geminilogin.pending()["url"] == result["url"]
    # The login method was pinned before the CLI started.
    assert "oauth-personal" in gemini._settings_path().read_text()  # noqa: SLF001


def test_a_good_code_signs_in_and_ends_the_cli(login_cli):
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    assert geminilogin.finish("  good  ") == {"ok": True}
    assert gemini.signed_in()
    assert geminilogin.pending() is None
    assert proc.poll() is not None  # not left running behind the card


def test_a_refused_code_reports_googles_words_and_moves_to_the_new_link(login_cli):
    geminilogin.begin()
    result = geminilogin.finish("bad")
    assert result["ok"] is False
    assert "invalid_grant" in result["error"] and "new link" in result["error"]
    assert geminilogin.pending()["url"].endswith("state=second&client_id=x")
    assert geminilogin.last_result() == result
    # ... and the second link still works.
    assert geminilogin.finish("good") == {"ok": True}


def test_a_second_refusal_ends_the_attempt(login_cli):
    geminilogin.begin()
    geminilogin.finish("bad")
    result = geminilogin.finish("worse")
    assert "invalid_grant" in result["error"] and "Start again" in result["error"]
    assert geminilogin.pending() is None


def test_a_code_with_a_space_in_it_is_not_sent(login_cli):
    geminilogin.begin()
    result = geminilogin.finish("half a paste")
    assert result["ok"] is False and "on its own" in result["error"]
    # Neither of the CLI's two attempts was spent: the first link is still live.
    assert geminilogin.pending()["url"].endswith("state=first&client_id=x")
    assert geminilogin.finish("")["ok"] is False
    assert geminilogin.pending()["url"].endswith("state=first&client_id=x")


def test_a_link_past_the_clis_own_timeout_is_gone(login_cli):
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    created = geminilogin._session["created_at"] = 1000.0  # noqa: SLF001
    assert geminilogin.pending(now=created + geminilogin.PENDING_TTL_SEC) is not None
    assert geminilogin.pending(now=created + geminilogin.PENDING_TTL_SEC + 1) is None
    assert proc.poll() is not None
    assert "expired" in geminilogin.finish("good")["error"]
    assert not gemini.signed_in()


def test_cancel_kills_the_cli(login_cli):
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    geminilogin.cancel()
    assert proc.poll() is not None and geminilogin.pending() is None


def test_begin_replaces_a_sign_in_already_in_progress(login_cli):
    geminilogin.begin()
    first = geminilogin._session["proc"]  # noqa: SLF001
    geminilogin.begin()
    assert first.poll() is not None
    assert geminilogin._session["proc"] is not first  # noqa: SLF001


def test_begin_takes_the_newest_link_when_the_cli_printed_more_than_one(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    fake_cli(
        "printf 'https://accounts.google.com/o/oauth2/v2/auth?state=stale\\n'\n"
        "printf 'https://accounts.google.com/o/oauth2/v2/auth?state=live\\n'\n"
        "printf 'Enter the authorization code: '\nread code\n"
    )
    try:
        assert geminilogin.begin()["url"].endswith("state=live")
    finally:
        geminilogin.cancel()


def test_a_cli_that_quit_on_its_own_is_no_longer_pending(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    fake_cli(
        "printf 'https://accounts.google.com/o/oauth2/v2/auth?state=x\\n'\n"
        "printf 'Enter the authorization code: '\nsleep 1\n"
    )
    assert geminilogin.begin()["ok"] is True
    geminilogin._session["proc"].wait(timeout=10)  # noqa: SLF001
    assert geminilogin.pending() is None
    assert "expired" in geminilogin.finish("good")["error"]


def test_begin_without_the_cli_says_where_to_get_it():
    result = geminilogin.begin()
    assert result["ok"] is False and "not installed" in result["error"]
    assert geminilogin.pending() is None


def test_a_cli_that_offers_no_link_is_reported_in_its_own_words(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 5.0)
    fake_cli("echo 'npm registry unreachable'\nexit 3\n")
    result = geminilogin.begin()
    assert result["ok"] is False and "npm registry unreachable" in result["error"]


def test_a_login_that_is_still_good_needs_no_link(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 5.0)
    fake_cli("echo 'welcome back'\nexit 0\n")
    sign_in()
    assert geminilogin.begin() == {"ok": True, "already": True}


def test_sign_out_forgets_the_login(fake_cli):
    fake_cli("exit 0\n")
    sign_in()
    geminilogin.sign_out()
    assert not gemini.signed_in()
    geminilogin.sign_out()  # twice is fine


# -------------------------------------------------------------------- the pages

@pytest.fixture
def client():
    return TestClient(main.app)


def test_the_settings_card_offers_the_install_first(client):
    page = client.get("/settings").text
    assert 'id="gemini-account"' in page
    assert "Gemini CLI not installed" in page
    assert 'action="/settings/gemini/install"' in page
    assert 'action="/settings/gemini/login/start"' not in page


def test_the_settings_card_offers_sign_in_once_installed(client, fake_cli):
    fake_cli("exit 0\n")
    page = client.get("/settings").text
    assert "not signed in" in page and "sign in with Google" in page
    assert "/settings/gemini/sign-out" not in page


def test_the_sign_in_round_trip_through_the_card(client, login_cli):
    client.post("/settings/gemini/login/start", follow_redirects=False)
    page = client.get("/settings").text
    assert "state=first&amp;client_id=x" in page and "finish sign-in" in page
    client.post("/settings/gemini/login/finish", data={"code": "bad"}, follow_redirects=False)
    page = client.get("/settings").text
    assert "invalid_grant" in page and "state=second&amp;client_id=x" in page
    client.post("/settings/gemini/login/finish", data={"code": "good"}, follow_redirects=False)
    page = client.get("/settings").text
    assert "Signed in." in page and "/settings/gemini/sign-out" in page
    client.post("/settings/gemini/sign-out", follow_redirects=False)
    assert "sign in with Google" in client.get("/settings").text


def test_cancel_from_the_card(client, login_cli):
    client.post("/settings/gemini/login/start", follow_redirects=False)
    client.post("/settings/gemini/login/cancel", follow_redirects=False)
    assert geminilogin.pending() is None


def test_a_failed_install_says_so_on_the_card(client, monkeypatch):
    monkeypatch.setattr(gemini, "install", lambda: (False, "no network"))
    response = client.post("/settings/gemini/install", follow_redirects=False)
    assert response.headers["location"] == "/settings?gemini=install-failed#gemini-account"
    assert "The install did not finish" in client.get("/settings?gemini=install-failed").text
    assert "The install did not finish" not in client.get("/settings").text


def test_the_project_picker_grays_gemini_out_until_it_is_ready(client, fake_cli):
    pid = db.create_project("Picker", "d")["id"]
    slug = db.get_project(pid)["slug"]
    page = client.get(f"/project/{slug}").text
    assert 'value="gemini-pro"' in page and "Gemini Pro (set up in Settings)" in page
    option = page.split('value="gemini-pro"')[1].split(">")[0]
    assert "disabled" in option
    fake_cli("exit 0\n")
    sign_in()
    page = client.get(f"/project/{slug}").text
    option = page.split('value="gemini-pro"')[1].split(">")[0]
    assert "disabled" not in option and "set up in Settings" not in page


def test_a_project_already_on_gemini_keeps_its_option_selectable(client):
    pid = db.create_project("Kept", "d")["id"]
    db.update_project(pid, model="gemini-pro")
    slug = db.get_project(pid)["slug"]
    page = client.get(f"/project/{slug}").text
    option = page.split('value="gemini-pro"')[1].split(">")[0]
    assert "selected" in option and "disabled" not in option
    other = page.split('value="gemini-flash"')[1].split(">")[0]
    assert "disabled" in other


def test_the_model_route_takes_a_gemini_alias_and_nothing_made_up(client):
    pid = db.create_project("Route", "d")["id"]
    slug = db.get_project(pid)["slug"]
    assert client.post(f"/project/{slug}/model", data={"model": "gemini-flash"},
                       follow_redirects=False).status_code == 303
    assert db.get_project(pid)["model"] == "gemini-flash"
    assert client.post(f"/project/{slug}/model", data={"model": "gemini-9001"},
                       follow_redirects=False).status_code == 400
    assert db.get_project(pid)["model"] == "gemini-flash"


# ------------------------------------------------------- through the worker

@pytest.mark.asyncio
@pytest.mark.parametrize("model, hooked", [("gemini-pro", False), ("opus", True)])
async def test_only_a_claude_run_opens_a_hook_scope(monkeypatch, model, hooked):
    """A hook scope the Gemini CLI never calls into would make the project page
    offer a pause that cannot engage, so none is opened for it."""
    from app import hookguard, worker

    pid = db.create_project("Worker", "d", stage="active")["id"]
    db.update_project(pid, model=model)
    seen: dict = {}

    async def stub_run(prompt, cwd, run_model, timeout_min, **kwargs):
        seen.update(kwargs, model=run_model, hears=hookguard.hears_midrun(kwargs["run_id"]))
        return agent_runner.RunResult(ok=True, result_text="done", report={"summary": ["x"]})

    monkeypatch.setattr(agent_runner, "run_claude", stub_run)
    await worker.run_project_task(db.get_project(pid), "build")
    assert seen["model"] == model
    assert (seen["settings_json"] is not None) is hooked
    assert (seen["mcp_config"] is not None) is hooked
    assert seen["hears"] is hooked
