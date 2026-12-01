"""The network door: only loopback, the tailnet, docker and named addresses in.

Filed by the security audit project on 2026-12-01: the portal answered every
device on the home LAN with no login, and a GET from the Wi-Fi fetched a
workspace's `master.key` and `.env`. Grouped by claim: which addresses pass,
where the allowlist comes from, the middleware in front of the real app, and
the second layer on the workspace file routes.

Addresses here are documentation-style private ones on purpose; the box's real
LAN addresses would trip the leak scan.
"""
from __future__ import annotations

import ipaddress

import pytest
from starlette.testclient import TestClient

from app import db, languard


@pytest.fixture
def lan(monkeypatch):
    """A machine whose own LAN address is 192.168.1.10, with no allow_from."""
    monkeypatch.setattr(languard, "own_addresses", lambda: ["192.168.1.10"])
    monkeypatch.setattr(languard, "configured", lambda *a, **k: [])
    monkeypatch.setattr(languard, "_networks", None)


# --------------------------------------------------------------------------
# allowed(): which peers pass
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.1.1",          # Debian's hostname alias
        "::1",
        "100.64.0.1",         # bottom of the tailnet range
        "100.127.255.254",    # top of it
        "fd7a:115c:a1e0::1",
        "172.17.0.2",         # docker0
        "172.31.255.1",       # top of the docker block
        "192.168.1.10",       # this machine dialing its own LAN address
        "::ffff:127.0.0.1",   # an IPv4 loopback peer on a dual-stack socket
        "testclient",         # in-process test client: no network peer
        "",
        None,
    ],
)
def test_these_peers_are_served(lan, host):
    assert languard.allowed(host)


@pytest.mark.parametrize(
    "host",
    [
        "192.168.1.50",       # a guest phone on the Wi-Fi
        "10.0.0.7",
        "100.63.255.255",     # just below the tailnet range
        "100.128.0.0",        # just above it
        "172.15.255.255",     # just below the docker block
        "172.32.0.0",         # just above it
        "8.8.8.8",
        "fd50:1234:5678:1::9",  # a LAN device's own IPv6 ULA
        "fe80::1",
        "::ffff:192.168.1.50",  # the guest phone again, written as mapped IPv6
        "not-an-address",
    ],
)
def test_these_peers_are_refused(lan, host):
    assert not languard.allowed(host)


def test_an_ipv6_zone_suffix_does_not_defeat_the_check(lan):
    assert languard.allowed("::1%lo")
    assert not languard.allowed("fe80::1%eno1")


# --------------------------------------------------------------------------
# where the allowlist comes from
# --------------------------------------------------------------------------

def test_allow_from_in_the_file_is_read():
    assert languard.configured(env={}, file_values={"allow_from": ["192.168.1.50"]}) == ["192.168.1.50"]


def test_a_single_string_is_one_entry():
    assert languard.configured(env={}, file_values={"allow_from": "10.0.0.0/8"}) == ["10.0.0.0/8"]


def test_the_environment_wins_over_the_file():
    got = languard.configured(
        env={"PORTAL_ALLOW_FROM": "10.0.0.7, 192.168.1.0/24"},
        file_values={"allow_from": ["8.8.8.8"]},
    )
    assert [x.strip() for x in got] == ["10.0.0.7", "192.168.1.0/24"]


def test_a_wrong_type_in_the_file_allows_nothing():
    assert languard.configured(env={}, file_values={"allow_from": 5}) == []


def test_an_allow_from_entry_lets_that_address_in():
    nets = languard.build(["192.168.1.50"], [])
    assert languard.allowed("192.168.1.50", nets)
    assert not languard.allowed("192.168.1.51", nets)


def test_a_bad_entry_is_skipped_and_the_rest_still_apply():
    nets = languard.build(["not a network", "10.0.0.0/8"], [])
    assert languard.allowed("10.1.2.3", nets)
    assert not languard.allowed("192.168.1.50", nets)


def test_listing_everything_turns_the_guard_off():
    nets = languard.build(["0.0.0.0/0", "::/0"], [])
    assert languard.allowed("8.8.8.8", nets)
    assert languard.allowed("2001:db8::1", nets)


def test_the_builtin_ranges_cannot_be_configured_away():
    nets = languard.build([], [])
    assert languard.allowed("100.66.0.1", nets)
    assert languard.allowed("127.0.0.1", nets)


def test_the_allowlist_is_read_once_per_process(monkeypatch):
    calls = []
    monkeypatch.setattr(languard, "_networks", None)
    monkeypatch.setattr(languard, "own_addresses", lambda: [])
    monkeypatch.setattr(languard, "configured", lambda *a, **k: calls.append(1) or [])
    languard.networks()
    languard.networks()
    assert calls == [1]


def test_own_addresses_come_from_the_kernel_reader(monkeypatch):
    from app import leakscan

    monkeypatch.setattr(leakscan, "local_addresses", lambda: ("192.168.1.10",))
    assert languard.own_addresses() == ["192.168.1.10"]


def test_builtin_ranges_are_the_ones_the_audit_named():
    nets = {str(ipaddress.ip_network(n)) for n in languard.BUILTIN}
    assert {"100.64.0.0/10", "fd7a:115c:a1e0::/48", "172.16.0.0/12", "127.0.0.0/8", "::1/128"} == nets


# --------------------------------------------------------------------------
# the middleware, in front of the real app
# --------------------------------------------------------------------------

@pytest.fixture
def project(temp_data_dir):
    from app import config

    db.create_project("Fridge", description="x", slug="fridge")
    ws = config.PROJECTS_DIR / "fridge"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "notes.txt").write_text("hello")
    (ws / ".env").write_text("TOKEN=abc")
    return ws


def _client(host: str) -> TestClient:
    from app import main

    return TestClient(main.app, client=(host, 50123))


def test_a_lan_device_gets_a_403_on_every_kind_of_route(lan, project):
    c = _client("192.168.1.50")
    for path in ("/", "/api/ping", "/download/fridge/notes.txt", "/raw/fridge/notes.txt",
                 "/static/app.js", "/project/fridge"):
        resp = c.get(path)
        assert resp.status_code == 403, path
        assert "192.168.1.50" in resp.text
        assert "allow_from" in resp.text


def test_a_lan_device_cannot_post_a_note(lan, project):
    before = len(db.list_journal(db.get_project_by_slug("fridge")["id"]))
    resp = _client("192.168.1.50").post("/project/fridge/note", data={"body": "run something"})
    assert resp.status_code == 403
    assert len(db.list_journal(db.get_project_by_slug("fridge")["id"])) == before


def test_a_tailnet_device_is_served(lan, project):
    c = _client("100.66.0.9")
    assert c.get("/api/ping").text == "pong"
    assert c.get("/download/fridge/notes.txt").content == b"hello"


def test_loopback_is_served(lan, project):
    assert _client("127.0.0.1").get("/api/ping").status_code == 200


def test_a_forwarded_for_header_does_not_get_a_lan_device_in(lan, project):
    resp = _client("192.168.1.50").get("/api/ping", headers={"X-Forwarded-For": "127.0.0.1"})
    assert resp.status_code == 403


def test_a_refused_websocket_is_closed(lan, project):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with _client("192.168.1.50").websocket_connect("/anything"):
            pass


def test_a_refusal_is_logged_once_per_address(lan, project, caplog, monkeypatch):
    monkeypatch.setattr(languard, "_refused_logged", {})
    c = _client("192.168.1.50")
    with caplog.at_level("WARNING", logger="portal.languard"):
        c.get("/")
        c.get("/api/ping")
    assert sum("192.168.1.50" in r.getMessage() for r in caplog.records) == 1


def test_the_guard_is_the_outermost_middleware():
    from app import main

    assert main.app.user_middleware[0].cls is languard.LanGuard


# --------------------------------------------------------------------------
# second layer: credential files are not served to anyone
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path",
    [".env", ".env.production", "config/master.key", "certs/site.pem", "x/.git/config",
     ".git/HEAD", "sub/.git", "ID.KEY", "a.p12"],
)
def test_credential_names_are_secret(path):
    assert languard.is_secret_path(path)


@pytest.mark.parametrize(
    "path",
    [".env.example", "env.md", "keys.txt", "data/app.db", ".portal/serve.json",
     "README.md", "keyboard.js", "gitignore.txt", "", ".gitignore"],
)
def test_ordinary_names_are_not(path):
    assert not languard.is_secret_path(path)


@pytest.mark.parametrize("route", ["/download", "/raw", "/file"])
def test_the_file_routes_refuse_a_credential_even_from_the_tailnet(lan, project, route):
    resp = _client("100.66.0.9").get(f"{route}/fridge/.env")
    assert resp.status_code == 403
    assert "TOKEN" not in resp.text


def test_a_symlink_to_a_credential_is_refused_too(lan, project):
    (project / "innocent.txt").symlink_to(project / ".env")
    resp = _client("100.66.0.9").get("/download/fridge/innocent.txt")
    assert resp.status_code == 403
