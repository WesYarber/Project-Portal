"""Gemini as a second agent (app/gemini.py, app/geminilogin.py).

No test here reaches Google or the real CLI. The runner is driven by a stub
"agy" that prints the Antigravity CLI's stream-json dialect (shapes from its
headless docs and from CLI 1.5.31's own error result), and the sign-in by a
stub that talks on the terminal the way the real one does: a link, a prompt,
exit 0 on a good code and an "Error:" line and exit 1 on a bad one. What only a
signed-in account can prove - that Google accepts a real code and a real run
completes - is not claimed by anything in this file.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
import textwrap

import pytest
from starlette.testclient import TestClient

from app import agent_runner, cliauth, db, gemini, geminilogin, headroom, main, manualgate

# What every stub answers before its own body: the two questions the portal
# asks of the CLI to know its state, and the sign-out. "Signed in" is a marker
# file beside the stub, standing in for wherever the real CLI keeps its token.
PRELUDE = r"""#!/bin/sh
here="$(dirname "$0")"
if [ "$1" = "--version" ]; then echo 9.9.9; exit 0; fi
if [ "$1" = "login" ] && [ "$2" = "--status" ]; then [ -f "$here/signed-in" ]; exit $?; fi
if [ "$1" = "logout" ]; then rm -f "$here/signed-in"; exit 0; fi
"""


@pytest.fixture
def fake_cli():
    """Install a stub at the portal's own CLI path."""

    def install(body: str) -> None:
        script = gemini.binary()
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(PRELUDE + textwrap.dedent(body))
        script.chmod(0o755)
        gemini.forget_probe()

    return install


def sign_in() -> None:
    (gemini.tool_dir() / "signed-in").write_text("")
    gemini.forget_probe()


def _step(index: int, kind: str, state: str = "DONE", **more) -> dict:
    return {"event": "step_update", "step_update": {
        "conversation_id": "conv-1", "step_index": index, "state": state, "step_type": kind, **more}}


STREAM = [
    {"event": "init", "conversation_id": "conv-1",
     "init": {"cwd": "/ws", "tools": ["run_command", "read_file"], "permission_mode": "always-proceed",
              "model": "gemini-4-neon-high"}},
    _step(0, "user_input"),
    _step(1, "agent_response", "ACTIVE", text_delta="Looking at "),
    _step(1, "agent_response", "DONE", text_delta="the files.\n"),
    _step(2, "tool", tool_name="run_command", duration_seconds=0.07,
          tool_info={"name": "run_command", "parameters": {"CommandLine": "ls"}, "output": "a\nb"}),
    _step(3, "tool", tool_name="read_file",
          tool_info={"name": "read_file", "parameters": {"Path": "nope"},
                     "error": {"type": "X", "message": "no such file"}}),
    _step(4, "checkpoint", duration_seconds=0.5),
    _step(5, "agent_response", "ACTIVE", text_delta="All "),
    _step(5, "agent_response", "DONE", text_delta="done."),
    {"event": "result", "result": {
        "conversation_id": "conv-1", "status": "SUCCESS", "response": "All done.",
        "duration_seconds": 9.1, "num_turns": 3,
        "usage": {"input_tokens": 1000, "output_tokens": 250, "thinking_tokens": 50,
                  "cache_read_tokens": 200, "total_tokens": 1500}}},
]


def _failed(error: str, status: str = "ERROR") -> dict:
    return {"event": "result", "result": {
        "conversation_id": "", "status": status, "response": "", "error": error, "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 0}}}


def emit(events: list[dict]) -> str:
    lines = "\n".join(json.dumps(e) for e in events)
    return f"cat <<'NDJSON'\n{lines}\nNDJSON\n"


def translate(events: list[dict]) -> list[dict]:
    t = gemini.Translator()
    return [out for e in events for out in t.feed(e)]


# ------------------------------------------------------------------ the names

def test_only_the_portals_own_aliases_are_gemini():
    assert gemini.is_gemini("gemini-neon") and gemini.is_gemini("gemini-hydrogen")
    for other in ("opus", "fable", "", None, "gemini-4-neon-high", "neon", "gemini-pro"):
        assert not gemini.is_gemini(other)
    assert gemini.cli_model("gemini-neon") == "gemini-4-neon-high"
    assert gemini.cli_model("gemini-carbon") == "gemini-4-carbon-high"
    assert gemini.cli_model("gemini-hydrogen") == "gemini-4-hydrogen-high"
    # Every alias the picker offers has a slug, and nothing else is offered.
    assert all(gemini.cli_model(value) != value for value in gemini.MODEL_VALUES)
    assert gemini.label("gemini-neon") == "Gemini 4 Neon"


# -------------------------------------------------------------- the translator

def test_the_stream_is_retold_in_claudes_shapes():
    out = translate(STREAM)
    assert out[0] == {"type": "system", "subtype": "init", "session_id": "conv-1",
                      "model": "gemini-4-neon-high", "tools": ["run_command", "read_file"]}
    # Fragments are joined into one message, released when the step is DONE.
    assert out[1]["message"]["content"] == [{"type": "text", "text": "Looking at the files."}]
    assert out[2]["message"]["content"][0] == {
        "type": "tool_use", "id": "step-2", "name": "run_command", "input": {"CommandLine": "ls"}}
    assert out[3]["type"] == "user"
    assert out[3]["message"]["content"][0] == {
        "type": "tool_result", "tool_use_id": "step-2", "content": "a\nb", "is_error": False}
    failed = out[5]["message"]["content"][0]
    assert failed["is_error"] is True and failed["content"] == "no such file"
    assert out[-2]["message"]["content"][0]["text"] == "All done."
    assert [e["type"] for e in out] == [
        "system", "assistant", "assistant", "user", "assistant", "user", "assistant", "result"]


def test_the_prompt_echo_and_checkpoints_are_not_passed_on():
    out = translate([_step(0, "user_input", text_delta="THE WHOLE PROMPT"), _step(1, "checkpoint")])
    assert out == []


def test_the_result_carries_the_response_and_claude_shaped_usage():
    result = translate(STREAM)[-1]
    assert result["is_error"] is False and result["subtype"] == "success"
    assert result["result"] == "All done."
    assert result["session_id"] == "conv-1"
    # Passed through as they come: thinking is already inside output_tokens.
    assert result["usage"] == {"input_tokens": 1000, "output_tokens": 250,
                               "cache_creation_input_tokens": 0, "cache_read_input_tokens": 200}
    assert result["total_cost_usd"] is None
    # Two model replies, whatever the CLI's own (user-turn) count says.
    assert result["num_turns"] == 2


def test_input_tokens_are_never_reduced_by_the_cache_even_with_no_thinking():
    # The old guess subtracted the cache whenever the parts summed to the
    # total, which a reply with no thinking always does. The CLI's input
    # already leaves the cache out (measured), so nothing is taken back.
    usage = {"input_tokens": 1200, "output_tokens": 300, "thinking_tokens": 0,
             "cache_read_tokens": 200, "total_tokens": 1500}
    result = translate([{"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": usage}}])[-1]
    assert result["usage"]["input_tokens"] == 1200
    assert result["usage"]["output_tokens"] == 300
    assert result["usage"]["cache_read_input_tokens"] == 200


def test_the_real_cli_stream_replays_with_measured_numbers():
    # Captured from agy 1.5.31 on Gemini 4 Neon: write a file, run it, reply.
    path = Path(__file__).parent / "fixtures" / "agy-1.5.31-stream.ndjson"
    out = translate([json.loads(line) for line in path.read_text().splitlines() if line.strip()])
    calls = [c["name"] for e in out if e["type"] == "assistant"
             for c in e["message"]["content"] if c["type"] == "tool_use"]
    assert calls == ["write_file", "run_command"]
    result = out[-1]
    assert result["result"] == "hi from gemini"
    assert result["is_error"] is False
    # The CLI said num_turns 1; three model steps ran.
    assert result["num_turns"] == 3
    assert result["usage"] == {"input_tokens": 13671, "output_tokens": 259,
                               "cache_creation_input_tokens": 0, "cache_read_input_tokens": 14241}


def test_file_links_into_the_workspace_become_relative():
    out = translate([
        {"event": "init", "conversation_id": "c", "init": {"cwd": "/ws/proj", "tools": []}},
        _step(1, "agent_response", text_delta="See [wc.py](file:///ws/proj/wc.py)."),
        {"event": "result", "result": {"status": "SUCCESS", "usage": {},
            "response": "Wrote [r](file:///ws/proj/.portal/report.json), not [x](file:///etc/x)."}},
    ])
    assert out[1]["message"]["content"][0]["text"] == "See [wc.py](wc.py)."
    assert out[-1]["result"] == "Wrote [r](.portal/report.json), not [x](file:///etc/x)."


def test_without_a_cwd_file_links_are_left_alone():
    out = translate([_step(1, "agent_response", text_delta="[a](file:///ws/a)")])
    assert out[0]["message"]["content"][0]["text"] == "[a](file:///ws/a)"


def test_a_result_without_a_turn_count_or_response_falls_back_to_what_was_seen():
    out = translate([
        _step(1, "agent_response", text_delta="Only this."),
        _step(2, "tool", tool_info={"name": "t", "parameters": {"a": 1}, "output": "x"}),
        {"event": "result", "result": {"status": "SUCCESS", "response": "", "usage": {}}},
    ])
    assert out[-1]["result"] == "Only this."
    assert out[-1]["num_turns"] == 1  # one model step; the tool ran inside it


def test_with_no_model_step_seen_the_turns_fall_back_to_what_was_told():
    out = translate([
        _step(2, "tool", tool_info={"name": "t", "parameters": {"a": 1}, "output": "x"}),
        {"event": "result", "result": {"status": "SUCCESS", "response": "", "num_turns": 9, "usage": {}}},
    ])
    assert out[-1]["num_turns"] == 1


def test_a_failed_result_carries_the_clis_error_not_the_last_message():
    out = translate([
        _step(1, "agent_response", "ACTIVE", text_delta="Working on it"),
        _failed("Quota exceeded"),
    ])
    # The half-said reply is still shown, then the failure.
    assert out[0]["message"]["content"][0]["text"] == "Working on it"
    assert out[-1]["is_error"] is True
    assert out[-1]["subtype"] == "error_during_execution"
    assert out[-1]["result"] == "Quota exceeded"


def test_any_status_but_success_is_a_failure_and_a_wordless_one_names_its_status():
    out = translate([{"event": "result", "result": {"status": "CANCELED", "response": "", "usage": {}}}])
    assert out[-1]["is_error"] is True and "CANCELED" in out[-1]["result"]


def test_a_tool_is_told_once_when_the_cli_announces_it_before_it_finishes():
    out = translate([
        _step(2, "tool", "ACTIVE", tool_name="run_command"),  # nothing to show yet
        _step(2, "tool", "ACTIVE", tool_name="run_command",
              tool_info={"name": "run_command", "parameters": {"CommandLine": "sleep 9"}}),
        _step(2, "tool", "DONE", tool_name="run_command",
              tool_info={"name": "run_command", "parameters": {"CommandLine": "sleep 9"}, "output": ""}),
    ])
    assert [e["type"] for e in out] == ["assistant", "user"]
    assert out[0]["message"]["content"][0]["input"] == {"CommandLine": "sleep 9"}
    # Succeeding in silence is not a failure.
    assert out[1]["message"]["content"][0] == {
        "type": "tool_result", "tool_use_id": "step-2", "content": "", "is_error": False}


def test_a_tool_step_releases_the_reply_before_it():
    out = translate([
        _step(1, "agent_response", "ACTIVE", text_delta="Let me look."),
        _step(2, "tool", tool_info={"name": "ls", "parameters": {}, "output": "x"}),
    ])
    assert [e["type"] for e in out] == ["assistant", "assistant", "user"]
    assert out[0]["message"]["content"][0]["text"] == "Let me look."
    assert out[1]["message"]["content"][0]["name"] == "ls"


def test_a_reply_is_released_the_moment_its_step_is_done():
    t = gemini.Translator()
    assert t.feed(_step(1, "agent_response", "ACTIVE", text_delta="Half")) == []
    out = t.feed(_step(1, "agent_response", "DONE", text_delta=" said."))
    assert [e["message"]["content"][0]["text"] for e in out] == ["Half said."]


def test_a_running_tool_is_shown_as_soon_as_its_parameters_are_known():
    t = gemini.Translator()
    assert t.feed(_step(2, "tool", "ACTIVE", tool_name="run_command")) == []
    out = t.feed(_step(2, "tool", "ACTIVE", tool_name="run_command",
                       tool_info={"name": "run_command", "parameters": {"CommandLine": "sleep 9"}}))
    assert [e["message"]["content"][0]["type"] for e in out] == ["tool_use"]


def test_a_schema_report_rides_the_result_like_claudes_but_only_a_successful_dict():
    report = {"summary": ["built it"], "journal_entry_md": "# hi"}
    ok = translate([{"event": "result", "result": {
        "status": "SUCCESS", "response": json.dumps(report), "structured_output": report, "usage": {}}}])[-1]
    assert ok["structured_output"] == report
    for status, structured in (("ERROR", report), ("SUCCESS", "not a dict"), ("SUCCESS", None)):
        out = translate([{"event": "result", "result": {
            "status": status, "response": "x", "structured_output": structured, "usage": {}}}])[-1]
        assert "structured_output" not in out, (status, structured)


def test_the_result_text_is_the_clis_response_and_a_failure_leads_with_its_error():
    said = _step(1, "agent_response", text_delta="A first thought.")
    ok = translate([said, {"event": "result", "result": {
        "status": "SUCCESS", "response": "The whole answer.", "usage": {}}}])[-1]
    assert ok["result"] == "The whole answer."
    bad = translate([said, {"event": "result", "result": {
        "status": "ERROR", "response": "partial words", "error": "model overloaded", "usage": {}}}])[-1]
    assert bad["result"] == "model overloaded"


@pytest.mark.parametrize("words", [
    "Error: authentication required. Run 'agy' to log in, then retry.",
    "authentication failed or timed out",
    "Error: not signed in; run 'agy login' to sign in",
    'token exchange failed: oauth2: "invalid_grant"',
])
def test_each_way_the_cli_says_it_has_no_login_is_recognized(words):
    assert gemini.looks_like_auth_failure("", words)
    assert not gemini.looks_like_auth_failure("the build failed", "exit status 2")


def test_unknown_events_are_dropped():
    assert translate([{"event": "telemetry", "x": 1}, {"nothing": True}, {"type": "init"}]) == []


# -------------------------------------------------------- install and status

def test_status_walks_missing_then_signed_out_then_ok(fake_cli):
    assert gemini.status()["state"] == "missing"
    assert "not installed" in gemini.unavailable_reason()
    assert gemini.build_cmd("gemini-neon") is None
    fake_cli("exit 0\n")
    assert gemini.status() == {"state": "signed_out", "installed": True, "signed_in": False, "version": "9.9.9"}
    assert "not signed in" in gemini.unavailable_reason()
    sign_in()
    assert gemini.status()["state"] == "ok" and gemini.ready()
    assert gemini.unavailable_reason() == ""


def test_the_state_is_remembered_briefly_but_a_run_always_looks_again(fake_cli, monkeypatch):
    fake_cli("exit 0\n")
    sign_in()
    assert gemini.ready()
    # Signed out behind the portal's back (somebody ran `agy logout` by hand).
    (gemini.tool_dir() / "signed-in").unlink()
    assert gemini.ready()  # the picker's answer is reused...
    assert "not signed in" in gemini.unavailable_reason()  # ...the spawn's is not
    assert not gemini.ready()  # and the fresh look replaced the remembered one
    # Past the TTL the remembered answer is dropped on its own.
    sign_in()
    assert gemini.ready()
    (gemini.tool_dir() / "signed-in").unlink()
    clock = gemini.time.monotonic()
    monkeypatch.setattr(gemini.time, "monotonic", lambda: clock + gemini.PROBE_TTL_SEC - 1)
    assert gemini.ready()
    monkeypatch.setattr(gemini.time, "monotonic", lambda: clock + gemini.PROBE_TTL_SEC + 1)
    assert not gemini.ready()


def test_a_cli_that_cannot_be_run_is_not_installed(fake_cli):
    fake_cli("exit 0\n")
    gemini.binary().chmod(0o644)
    gemini.forget_probe()
    assert not gemini.installed() and gemini.status()["state"] == "missing"


def test_an_agy_on_path_is_not_the_portals(monkeypatch, tmp_path):
    """Somebody's own install is not what the portal drives; only its own copy counts."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "agy").write_text("#!/bin/sh\n")
    (bindir / "agy").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    assert not gemini.installed()


def test_the_argv_is_headless_and_carries_no_prompt(fake_cli):
    fake_cli("exit 0\n")
    cmd = gemini.build_cmd("gemini-hydrogen")
    assert cmd == [str(gemini.binary()), "--model", "gemini-4-hydrogen-high",
                   "--input-format", "stream-json", "--output-format", "stream-json",
                   "--dangerously-skip-permissions"]


def test_the_report_schema_is_passed_on_only_when_given(fake_cli):
    fake_cli("exit 0\n")
    assert "--json-schema" not in gemini.build_cmd("gemini-neon")
    assert "--json-schema" not in gemini.build_cmd("gemini-neon", json_schema="")
    assert gemini.build_cmd("gemini-neon", json_schema='{"type":"object"}')[-2:] == [
        "--json-schema", '{"type":"object"}']


def test_the_prompt_goes_in_as_one_json_line():
    payload = gemini.stdin_payload('line one\nline "two"')
    assert payload.endswith("\n") and payload.count("\n") == 1
    assert json.loads(payload) == {"event": "user", "message": {"content": 'line one\nline "two"'}}


def test_the_environment_cannot_bill_anything_but_the_login():
    billed = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
              "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT",
              "GOOGLE_APPLICATION_CREDENTIALS")
    env = gemini.spawn_env({"PATH": "/bin", "HOME": "/home/x", **{name: "k" for name in billed}})
    # HOME is left alone: the agent's git, ssh and bun all read it too.
    assert env == {"PATH": "/bin", "HOME": "/home/x"}


# ----------------------------------------------------------------- the install

def _release(monkeypatch, payload: bytes = b"#!/bin/sh\necho 2.0.0\n", sha: str | None = None,
             version: str = "2.0.0", member: str = "antigravity"):
    """Stand in for Google's release server: a manifest and the tarball it names."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    blob = buf.getvalue()
    manifest = {"version": version, "url": "https://example.invalid/cli.tar.gz",
                "sha512": sha or hashlib.sha512(blob).hexdigest()}
    asked: list[str] = []

    def fetch(url, timeout):
        asked.append(url)
        return blob if url == manifest["url"] else json.dumps(manifest).encode()

    monkeypatch.setattr(gemini, "_fetch", fetch)
    monkeypatch.setattr(gemini, "_platform", lambda: "linux_amd64")
    return asked


def test_install_downloads_checks_and_unpacks_the_binary(monkeypatch):
    asked = _release(monkeypatch)
    ok, detail = gemini.install()
    assert ok and "2.0.0" in detail
    assert asked == [f"{gemini.MANIFEST_BASE}/linux_amd64.json", "https://example.invalid/cli.tar.gz"]
    assert gemini.installed() and gemini.version() == "2.0.0"
    # Nothing of the download is left beside it.
    assert sorted(p.name for p in gemini.tool_dir().iterdir()) == ["agy"]


def test_install_throws_away_a_download_that_fails_the_checksum(monkeypatch, fake_cli):
    fake_cli("exit 0\n")
    before = gemini.binary().read_text()
    _release(monkeypatch, sha="0" * 128)
    ok, detail = gemini.install()
    assert not ok and "checksum" in detail
    # The copy already installed is untouched, and no debris.
    assert gemini.binary().read_text() == before
    assert sorted(p.name for p in gemini.tool_dir().iterdir()) == ["agy"]


def test_install_skips_the_download_when_already_the_newest(monkeypatch, fake_cli):
    fake_cli("exit 0\n")  # answers --version with 9.9.9
    asked = _release(monkeypatch, version="9.9.9")
    ok, detail = gemini.install()
    assert ok and "already" in detail
    assert asked == [f"{gemini.MANIFEST_BASE}/linux_amd64.json"]
    asked = _release(monkeypatch, version="10.0.0")
    assert gemini.install()[0] and len(asked) == 2
    assert gemini.version() == "2.0.0"  # the new binary's own answer


def test_install_reports_a_manifest_it_cannot_use(monkeypatch):
    _release(monkeypatch)
    monkeypatch.setattr(gemini, "_fetch", lambda url, timeout: b"<html>busy</html>")
    assert "manifest" in gemini.install()[1]
    monkeypatch.setattr(gemini, "_fetch", lambda url, timeout: json.dumps(
        {"version": "1", "url": "http://plain.example/cli.tar.gz", "sha512": "ab"}).encode())
    ok, detail = gemini.install()
    assert not ok and "did not name a download" in detail
    assert not gemini.installed()


def test_install_reports_a_tarball_without_the_cli_and_a_machine_with_no_build(monkeypatch):
    _release(monkeypatch, member="something-else")
    ok, detail = gemini.install()
    assert not ok and "failed" in detail and not gemini.installed()
    monkeypatch.setattr(gemini, "_platform", lambda: None)
    assert "publishes no Antigravity CLI" in gemini.install()[1]


def test_the_platform_name_is_the_release_servers(monkeypatch):
    for system, machine, want in (("Linux", "x86_64", "linux_amd64"), ("Linux", "aarch64", "linux_arm64"),
                                  ("Darwin", "arm64", "darwin_arm64"), ("Windows", "AMD64", None),
                                  ("Linux", "riscv64", None)):
        monkeypatch.setattr(gemini.platform, "system", lambda s=system: s)
        monkeypatch.setattr(gemini.platform, "machine", lambda m=machine: m)
        assert gemini._platform() == want  # noqa: SLF001


# ------------------------------------------------------------ which model runs

def _project(model):
    pid = db.create_project("Gem", "d")["id"]
    db.update_project(pid, model=model)
    return db.get_project(pid)


def test_a_project_can_be_put_on_gemini():
    assert agent_runner.resolve_model(_project("gemini-neon")) == "gemini-neon"


def test_the_global_default_cannot_be_gemini():
    """One-off tasks, reflects and follow-ups all run on the global model and
    lean on Claude-only features; a Gemini value there is ignored."""
    db.set_setting("worker_model", "gemini-neon")
    assert not gemini.is_gemini(agent_runner.resolve_model(None))
    assert not gemini.is_gemini(agent_runner.resolve_model(_project(None)))


def test_a_spend_down_does_not_route_a_gemini_project_onto_claude(monkeypatch):
    from app import pacing

    monkeypatch.setattr(pacing, "spending_down", lambda now=None: True)
    assert agent_runner.resolve_model(_project("haiku")) != "haiku"  # the control: Claude is routed
    assert agent_runner.resolve_model(_project("gemini-hydrogen")) == "gemini-hydrogen"


def test_a_full_claude_window_does_not_refuse_a_gemini_run():
    snap = {"ok": True, "windows": [{"key": "five_hour", "label": "session", "percent": 100.0,
                                     "resets_at": "2026-12-16T05:00:00+00:00"}]}
    assert manualgate.refusal("opus", snap) is not None
    assert manualgate.refusal("gemini-neon", snap) is None


# -------------------------------------------------------------------- one run

@pytest.mark.asyncio
async def test_a_run_goes_through_the_cli_and_comes_back_claude_shaped(tmp_path, fake_cli):
    fake_cli(
        'cat > "$PWD/prompt.seen"\n'
        'echo "$@" > "$PWD/argv.seen"\n'
        'mkdir -p .portal && echo \'{"summary": ["built it"]}\' > .portal/report.json\n'
        + emit(STREAM)
    )
    sign_in()
    seen: list[dict] = []
    ws = tmp_path / "ws"
    result = await agent_runner.run_claude(
        "the prompt,\non stdin", ws, "gemini-neon", timeout_min=1,
        on_event=lambda event, lines: seen.append(event),
        # The schema is passed on; the Claude-only arguments are dropped.
        json_schema='{"type":"object"}', settings_json='{"hooks":{}}', mcp_config='{}',
        resume_session="abc", max_turns=7,
    )
    assert result.ok
    # One NDJSON line carrying the whole prompt, then EOF.
    assert (ws / "prompt.seen").read_text() == gemini.stdin_payload("the prompt,\non stdin")
    argv = (ws / "argv.seen").read_text().strip()
    assert argv == ("--model gemini-4-neon-high --input-format stream-json "
                    "--output-format stream-json --dangerously-skip-permissions "
                    '--json-schema {"type":"object"}')
    # This stream's result carries no structured output, so the file is read.
    assert result.report == {"summary": ["built it"]} and result.report_source == "file"
    assert result.session_id == "conv-1"
    assert result.result_text == "All done."
    assert result.usage["cache_read_input_tokens"] == 200
    assert result.cost_usd is None
    assert [e["type"] for e in seen] == [
        "system", "assistant", "assistant", "user", "assistant", "user", "assistant", "result"]


@pytest.mark.asyncio
async def test_a_schema_report_wins_over_the_file_and_the_summary_is_its_bullets(tmp_path, fake_cli):
    # agy 1.5.31 with --json-schema: the final reply is the report as JSON,
    # and the result carries it parsed. Measured on a live run 2026-12-16.
    report = {"summary": ["built it", "tested it"], "journal_entry_md": "# done"}
    stream = [
        {"event": "init", "conversation_id": "conv-9", "init": {"model": "m", "cwd": "/w"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE",
         "step_type": "agent_response", "text_delta": json.dumps(report)}},
        {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "conv-9",
         "response": json.dumps(report) + "\n", "structured_output": report, "usage": {}}},
    ]
    fake_cli("cat > /dev/null\n"
             "mkdir -p .portal && echo '{\"summary\": [\"the file\"]}' > .portal/report.json\n"
             + emit(stream))
    sign_in()
    result = await agent_runner.run_claude(
        "p", tmp_path / "ws", "gemini-neon", timeout_min=1, json_schema='{"type":"object"}')
    assert result.ok
    assert result.report == report and result.report_source == "structured"
    assert result.result_text == "built it; tested it"


@pytest.mark.asyncio
async def test_a_run_is_refused_before_spawning_when_the_cli_is_missing(tmp_path):
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert not result.ok
    assert "not installed" in result.result_text and "Settings" in result.result_text


@pytest.mark.asyncio
async def test_a_run_is_refused_before_spawning_when_signed_out(tmp_path, fake_cli):
    fake_cli('touch "$PWD/ran"\n')
    ws = tmp_path / "ws"
    result = await agent_runner.run_claude("p", ws, "gemini-neon", timeout_min=1)
    assert not result.ok and "not signed in" in result.result_text
    assert not (ws / "ran").exists()


@pytest.mark.asyncio
async def test_a_dead_login_mid_flight_is_named_and_leaves_the_claude_login_alone(tmp_path, fake_cli):
    # What CLI 1.5.31 really does when its login is gone: words on stderr, an
    # ERROR result on stdout, exit 1.
    fake_cli("cat > /dev/null\n"
             "echo \"Error: authentication required. Run 'agy' to log in, then retry.\" >&2\n"
             + emit([_failed("authentication failed or timed out")]) + "exit 1\n")
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert not result.ok
    assert result.result_text.startswith("Gemini is no longer signed in")
    # Not a Claude login failure and not a Claude usage limit: neither hold is armed.
    assert result.auth_failed is False and result.is_rate_limited is False
    assert not cliauth.expired()


@pytest.mark.asyncio
async def test_a_dead_login_is_recognized_from_stderr_alone(tmp_path, fake_cli):
    fake_cli("cat > /dev/null\necho \"Error: not signed in; run 'agy login' to sign in\" >&2\nexit 1\n")
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert result.result_text.startswith("Gemini is no longer signed in")


@pytest.mark.asyncio
async def test_a_spent_quota_is_named_and_is_not_a_claude_limit(tmp_path, fake_cli):
    fake_cli("cat > /dev/null\n" + emit([
        STREAM[0], _failed("You have reached your usage limit for Gemini models; resets in 3h"),
    ]) + "exit 1\n")
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert not result.ok
    assert result.result_text.startswith("Gemini's quota for this Google account is used up")
    assert "resets in 3h" in result.result_text
    assert result.is_rate_limited is False


@pytest.mark.asyncio
async def test_any_other_failure_keeps_the_clis_own_words(tmp_path, fake_cli):
    fake_cli('cat > /dev/null\necho "segfault in the flux capacitor" >&2\nexit 1\n')
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert result.result_text == "segfault in the flux capacitor"


@pytest.mark.asyncio
async def test_a_model_the_cli_refuses_fails_the_run_with_its_words(tmp_path, fake_cli):
    fake_cli("cat > /dev/null\n" + emit([_failed('unknown model "gemini-4-neon-high"')]) + "exit 1\n")
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert not result.ok and result.result_text == 'unknown model "gemini-4-neon-high"'


@pytest.mark.asyncio
async def test_a_gemini_success_does_not_clear_an_expired_claude_login(tmp_path, fake_cli):
    cliauth.note_failure("login expired")
    assert cliauth.expired()
    fake_cli("cat > /dev/null\n" + emit(STREAM))
    sign_in()
    result = await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert result.ok
    assert cliauth.expired()


@pytest.mark.asyncio
async def test_a_gemini_run_is_not_measured_against_the_claude_window(tmp_path, fake_cli, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(headroom, "stamp_start", lambda run_id: calls.append("start"))
    monkeypatch.setattr(headroom, "stamp_end", lambda run_id: calls.append("end"))
    fake_cli("cat > /dev/null\n" + emit(STREAM))
    sign_in()
    await agent_runner.run_claude("p", tmp_path / "ws", "gemini-neon", timeout_min=1)
    assert calls == []


# ------------------------------------------------------------------ signing in

# Talks on the terminal the way `agy login --no-browser` 1.5.31 does: link,
# prompt, then exit 0 with the login stored or an "Error:" line and exit 1.
# There is no second try on one link.
LOGIN_STUB = r"""
[ "$1" = "login" ] && [ "$2" = "--no-browser" ] || { echo "unexpected: $*"; exit 9; }
n=$(cat "$here/attempts" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$here/attempts"
printf 'Open this URL in a browser to sign in with Google:\n\n'
printf '  https://accounts.google.com/o/oauth2/auth?state=try%s&client_id=x\n\n' "$n"
printf 'Paste the authorization code (or full callback URL) and press Enter:\n'
read code
if [ "$code" = "good" ]; then
  touch "$here/signed-in"
  exit 0
fi
printf 'W1216 01:09:20.1 1 token_storage.go:699] keyring Error: not provided by any .service files\n'
printf 'E1216 01:09:20.305992       1 unified_oauth.go:278] unifiedOAuth: token exchange failed\n'
printf 'Error: token exchange failed: oauth2: "invalid_grant" "Bad Request"\n'
exit 1
"""


@pytest.fixture
def login_cli(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    monkeypatch.setattr(geminilogin, "ANSWER_WAIT_SEC", 10.0)
    fake_cli(LOGIN_STUB)
    yield
    geminilogin.cancel()


def test_begin_shows_the_link_the_cli_printed(login_cli):
    result = geminilogin.begin()
    assert result == {"ok": True, "url": "https://accounts.google.com/o/oauth2/auth?state=try1&client_id=x"}
    assert geminilogin.pending()["url"] == result["url"]


def test_a_good_code_signs_in_and_ends_the_cli(login_cli):
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    assert not gemini.signed_in()  # and that answer is now remembered...
    assert geminilogin.finish("  good  ") == {"ok": True}
    assert gemini.signed_in()  # ...but the sign-in dropped it
    assert geminilogin.pending() is None
    assert proc.poll() is not None  # not left running behind the card


def test_a_refused_code_reports_googles_words_and_ends_the_attempt(login_cli):
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    result = geminilogin.finish("bad")
    assert result["ok"] is False
    # Google's words, not the CLI's log line above them and not the echoed code.
    assert result["error"].startswith(
        'Google refused that code (token exchange failed: oauth2: "invalid_grant" "Bad Request").')
    assert "Start again" in result["error"]
    assert geminilogin.last_result() == result
    assert geminilogin.pending() is None and proc.poll() is not None
    # A new attempt is a new link, and it works.
    assert geminilogin.begin()["url"].endswith("state=try2&client_id=x")
    assert geminilogin.finish("good") == {"ok": True}


def test_a_cli_that_exits_without_a_word_is_not_a_sign_in(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    monkeypatch.setattr(geminilogin, "ANSWER_WAIT_SEC", 10.0)
    fake_cli("printf 'https://accounts.google.com/o/oauth2/auth?state=x\\n'\n"
             "printf 'Paste the authorization code\\n'\nread code\nexit 0\n")
    geminilogin.begin()
    result = geminilogin.finish("anything")
    assert result["ok"] is False and "did not confirm" in result["error"]


def test_a_cli_that_never_answers_the_code_is_given_up_on(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    monkeypatch.setattr(geminilogin, "ANSWER_WAIT_SEC", 0.5)
    fake_cli("printf 'https://accounts.google.com/o/oauth2/auth?state=x\\n'\n"
             "printf 'Paste the authorization code\\n'\nread code\nsleep 30\n")
    geminilogin.begin()
    proc = geminilogin._session["proc"]  # noqa: SLF001
    result = geminilogin.finish("anything")
    assert result["ok"] is False and "did not answer in time" in result["error"]
    assert proc.poll() is not None and geminilogin.pending() is None


def test_a_code_with_a_space_in_it_is_not_sent(login_cli):
    geminilogin.begin()
    result = geminilogin.finish("half a paste")
    assert result["ok"] is False and "on its own" in result["error"]
    # The link's one try was not spent: it is still live.
    assert geminilogin.pending()["url"].endswith("state=try1&client_id=x")
    assert geminilogin.finish("")["ok"] is False
    assert geminilogin.pending()["url"].endswith("state=try1&client_id=x")
    assert geminilogin.finish("good") == {"ok": True}


def test_a_link_left_too_long_is_gone(login_cli):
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
        "printf 'https://accounts.google.com/o/oauth2/auth?state=stale\\n'\n"
        "printf 'https://accounts.google.com/o/oauth2/auth?state=live\\n'\n"
        "printf 'Paste the authorization code (or full callback URL) and press Enter:\\n'\nread code\n"
    )
    try:
        assert geminilogin.begin()["url"].endswith("state=live")
    finally:
        geminilogin.cancel()


def test_a_cli_that_quit_on_its_own_is_no_longer_pending(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 10.0)
    fake_cli(
        "printf 'https://accounts.google.com/o/oauth2/auth?state=x\\n'\n"
        "printf 'Paste the authorization code: '\nsleep 1\n"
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
    fake_cli("echo 'release server unreachable'\nexit 3\n")
    result = geminilogin.begin()
    assert result["ok"] is False and "release server unreachable" in result["error"]


def test_a_login_that_is_still_good_needs_no_link(fake_cli, monkeypatch):
    monkeypatch.setattr(geminilogin, "LINK_WAIT_SEC", 5.0)
    fake_cli("echo 'already signed in'\nexit 0\n")
    assert not gemini.signed_in()
    # Signed in since the portal last asked (by hand, in a terminal): begin
    # looks again rather than trusting what it remembered.
    (gemini.tool_dir() / "signed-in").write_text("")
    assert geminilogin.begin() == {"ok": True, "already": True}


def test_sign_out_asks_the_cli_to_forget_the_login(fake_cli):
    fake_cli("exit 0\n")
    sign_in()
    assert gemini.signed_in()
    geminilogin.sign_out()
    assert not (gemini.tool_dir() / "signed-in").exists()
    assert not gemini.signed_in()
    geminilogin.sign_out()  # twice is fine


# -------------------------------------------------------------------- the pages

@pytest.fixture
def client():
    return TestClient(main.app)


def test_the_settings_card_offers_the_install_first(client):
    page = client.get("/settings").text
    assert 'id="gemini-account"' in page
    assert "Antigravity CLI not installed" in page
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
    assert "state=try1&amp;client_id=x" in page and "finish sign-in" in page
    client.post("/settings/gemini/login/finish", data={"code": "bad"}, follow_redirects=False)
    page = client.get("/settings").text
    # Refused: Google's words, and the card is back to offering a fresh start.
    assert "invalid_grant" in page and "finish sign-in" not in page and "sign in with Google" in page
    client.post("/settings/gemini/login/start", follow_redirects=False)
    assert "state=try2&amp;client_id=x" in client.get("/settings").text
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
    assert 'value="gemini-neon"' in page and "Gemini 4 Neon (set up in Settings)" in page
    option = page.split('value="gemini-neon"')[1].split(">")[0]
    assert "disabled" in option
    fake_cli("exit 0\n")
    sign_in()
    page = client.get(f"/project/{slug}").text
    option = page.split('value="gemini-neon"')[1].split(">")[0]
    assert "disabled" not in option and "set up in Settings" not in page


def test_a_project_already_on_gemini_keeps_its_option_selectable(client):
    pid = db.create_project("Kept", "d")["id"]
    db.update_project(pid, model="gemini-neon")
    slug = db.get_project(pid)["slug"]
    page = client.get(f"/project/{slug}").text
    option = page.split('value="gemini-neon"')[1].split(">")[0]
    assert "selected" in option and "disabled" not in option
    other = page.split('value="gemini-hydrogen"')[1].split(">")[0]
    assert "disabled" in other


def test_the_model_route_takes_a_gemini_alias_and_nothing_made_up(client):
    pid = db.create_project("Route", "d")["id"]
    slug = db.get_project(pid)["slug"]
    assert client.post(f"/project/{slug}/model", data={"model": "gemini-hydrogen"},
                       follow_redirects=False).status_code == 303
    assert db.get_project(pid)["model"] == "gemini-hydrogen"
    assert client.post(f"/project/{slug}/model", data={"model": "gemini-9001"},
                       follow_redirects=False).status_code == 400
    assert db.get_project(pid)["model"] == "gemini-hydrogen"


# ------------------------------------------------------- through the worker

@pytest.mark.asyncio
@pytest.mark.parametrize("model, hooked", [("gemini-neon", False), ("opus", True)])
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
    # The one hook a Gemini run does carry: the write guardrail, by URL.
    assert (seen["guard_url"] is not None) is not hooked


# ------------------------------------------------------------------- the quota

# The shape of `agy usage --json` as CLI 1.5.31 printed it on 2026-12-16.
USAGE_JSON = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.7204,
         "reset_time": "2026-12-21T05:43:48Z"},
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.5521,
         "reset_time": "2026-12-16T04:53:01Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1}]}]}}}

NOW = gemini.datetime(2026, 12, 16, 2, 10, 0, tzinfo=gemini.timezone.utc)


def test_the_quota_is_read_as_percent_left_with_the_five_hour_window_first():
    assert gemini.parse_usage(USAGE_JSON, NOW) == [{"name": "Gemini Models", "buckets": [
        {"window": "5h", "label": "five-hour limit", "percent_left": 55, "resets_in": "2h 43m"},
        {"window": "weekly", "label": "weekly limit", "percent_left": 72, "resets_in": "5d 3h"}]}]


def test_a_quota_reading_survives_odd_buckets():
    payload = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
        {"window": "5h", "remaining_fraction": True},
        {"window": "5h", "remaining_fraction": "0.5"},
        {"window": "weekly", "remaining_fraction": 1.4, "reset_time": "not a time"},
        {"window": "daily", "name": "Daily Limit", "remaining_fraction": -0.2,
         "reset_time": "2026-12-16T02:10:30"}]}]}}}
    assert gemini.parse_usage(payload, NOW)[0]["buckets"] == [
        {"window": "weekly", "label": "weekly limit", "percent_left": 100, "resets_in": ""},
        {"window": "daily", "label": "Daily Limit", "percent_left": 0, "resets_in": ""}]
    assert gemini.parse_usage({}, NOW) == []
    assert gemini.parse_usage({"command": {"data": {"groups": [{"name": "Gemini Models"}]}}}, NOW) == []


def test_a_reset_time_reads_in_the_largest_two_units():
    at = lambda **kw: (NOW + gemini.timedelta(**kw)).isoformat()  # noqa: E731
    assert gemini._until(at(days=2), NOW) == "2d"
    assert gemini._until(at(hours=3), NOW) == "3h"
    assert gemini._until(at(hours=1, minutes=5), NOW) == "1h 05m"
    assert gemini._until(at(minutes=12, seconds=59), NOW) == "12m"
    assert gemini._until(at(minutes=-5), NOW) == "0m"


def _usage_cli(fake_cli, payload=USAGE_JSON, rc=0):
    counter = gemini.tool_dir() / "usage-asks"
    fake_cli(f"""\
if [ "$1" = "usage" ] && [ "$2" = "--json" ]; then
  echo x >> "{counter}"
  cat <<'JSON'
{json.dumps(payload)}
JSON
  exit {rc}
fi
exit 0
""")
    return lambda: len(counter.read_text().splitlines()) if counter.exists() else 0


def test_the_quota_is_only_asked_of_a_signed_in_cli_and_is_remembered(fake_cli, monkeypatch):
    asks = _usage_cli(fake_cli)
    assert gemini.usage() is None and asks() == 0
    sign_in()
    groups = gemini.usage()
    assert [g["name"] for g in groups] == ["Gemini Models"] and asks() == 1
    assert gemini.usage() == groups and asks() == 1
    clock = gemini.time.monotonic()
    monkeypatch.setattr(gemini.time, "monotonic", lambda: clock + gemini.USAGE_TTL_SEC + 1)
    gemini.usage()
    assert asks() == 2
    gemini.usage(fresh=True)
    assert asks() == 3


def test_a_quota_the_cli_cannot_give_is_none_and_not_asked_again_at_once(fake_cli):
    asks = _usage_cli(fake_cli, rc=1)
    sign_in()
    assert gemini.usage() is None and gemini.usage() is None and asks() == 1
    gemini.binary().write_text(PRELUDE + 'if [ "$1" = "usage" ]; then echo "not json"; exit 0; fi\n')
    assert gemini.usage(fresh=True) is None


def test_the_settings_card_shows_the_quota_only_when_signed_in(fake_cli):
    _usage_cli(fake_cli)
    client = TestClient(main.app)
    assert "of the five-hour limit left" not in client.get("/settings").text
    sign_in()
    page = client.get("/settings").text
    assert "Gemini Models:" in page and "<strong>55%</strong> of the five-hour limit left" in page
    assert "<strong>72%</strong> of the weekly limit left" in page
    assert "Claude and GPT" not in page
