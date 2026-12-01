"""Who may talk to the portal at all: the network-level door.

The portal has no login. That was a deliberate trade when the only way in was
the tailnet, but uvicorn binds `0.0.0.0`, so the same unauthenticated app also
answered every device on the home LAN: a guest's phone, the TV, a smart plug.
The security audit project measured what that meant on 2026-12-01 - a plain GET
from the Wi-Fi fetched a workspace's `master.key` and `.env`, and a POST could
queue an agent run, which executes as the portal's user. Nothing a person does
needed that door open: phones and the Mac reach the portal over Tailscale, and
`tailscale serve` fronts the HTTPS name from 127.0.0.1.

So every request is judged by the address of the socket it arrived on, before
any route sees it, and refused with a 403 unless that address is:

- loopback (`tailscale serve`, `deploy/` scripts, the agents themselves);
- the tailnet's CGNAT and ULA ranges, which only devices signed into the
  tailnet can hold;
- the private 172.16.0.0/12 block Docker draws its bridges from, so a container
  on this box can still reach the portal by the host's address;
- one of this machine's own addresses, since a process here dialing the LAN IP
  arrives *from* the LAN IP;
- anything listed in `allow_from` (portal.toml, or `PORTAL_ALLOW_FROM` as a
  comma-separated list), which is how a machine that can only arrive over the
  LAN - a render box the tailnet ACL keeps out - is let in by name. Listing
  `0.0.0.0/0` and `::/0` turns the guard off entirely.

**Never X-Forwarded-For.** The address is `scope["client"]`, which is the
socket peer. A header is whatever the sender typed. (uvicorn does rewrite the
client from X-Forwarded-For, but only for a request whose socket came from its
`forwarded_allow_ips` - loopback by default - so a LAN device cannot use that
to pose as anything.)

A request with no network peer at all (a unix socket, or the in-process test
client, which reports the literal host `testclient`) is let through: there is
no remote party on the other end to refuse.

The module keeps one decision process-wide: which networks are allowed, read
once from the config at the first request and kept until the service restarts,
the same lifetime every other `portal.toml` key has.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import time
from typing import Iterable, Mapping, Optional, Union

from app import site

log = logging.getLogger("portal.languard")

Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# Always allowed, whatever the config says. Each is reachable only from this
# machine or from a device the owner signed into the tailnet.
BUILTIN = (
    "127.0.0.0/8",            # loopback (Debian's 127.0.1.1 hostname alias too)
    "::1/128",
    "100.64.0.0/10",          # Tailscale IPv4 (CGNAT)
    "fd7a:115c:a1e0::/48",    # Tailscale IPv6
    "172.16.0.0/12",          # Docker bridges (docker0 and compose networks)
)

CONFIG_KEY = "allow_from"
ENV_KEY = "PORTAL_ALLOW_FROM"

# Hosts that mean "no network peer". Starlette's TestClient reports the
# literal `testclient`; a unix-socket server reports no client at all. Neither
# can be produced by a remote device: uvicorn always fills the host from the
# socket's own peer address.
NO_PEER = ("", "testclient")

# A refused address is logged once per this many seconds, so a device on the
# LAN polling every few seconds does not fill the journal.
LOG_EVERY_SEC = 3600

# None until the first request reads the config; then the allowed networks.
_networks: Optional[tuple[Network, ...]] = None
# address -> when it was last logged as refused.
_refused_logged: dict[str, float] = {}


def parse_networks(entries: Iterable[str]) -> tuple[list[Network], list[str]]:
    """The networks in `entries`, plus the ones that did not parse.

    A bare address is a /32 (or /128). A bad entry is reported, not fatal: one
    typo in portal.toml must not stop the portal booting, and it fails closed
    anyway - an entry that does not parse allows nothing.
    """
    good: list[Network] = []
    bad: list[str] = []
    for raw in entries:
        text = str(raw).strip()
        if not text:
            continue
        try:
            good.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            bad.append(text)
    return good, bad


def configured(
    env: Optional[Mapping[str, str]] = None,
    file_values: Optional[Mapping[str, object]] = None,
) -> list[str]:
    """The `allow_from` entries this install was given. The environment wins
    over the file, like every other PORTAL_ key."""
    env = os.environ if env is None else env
    raw_env = (env.get(ENV_KEY) or "").strip()
    if raw_env:
        return [part for part in raw_env.replace(";", ",").split(",") if part.strip()]
    if file_values is None:
        file_values = site.read_file(site.config_path(env))
    raw = file_values.get(CONFIG_KEY)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(x) for x in raw if str(x).strip()]


def own_addresses() -> list[str]:
    """Every address this machine answers on, read from the kernel."""
    from app import leakscan  # the one place that already reads `ip addr`

    try:
        return list(leakscan.local_addresses())
    except Exception:  # pragma: no cover - defensive
        log.debug("Could not read this machine's addresses", exc_info=True)
        return []


def build(extra: Iterable[str], own: Iterable[str]) -> tuple[Network, ...]:
    """The full allowlist: the built-in ranges, this machine, then `extra`."""
    nets, _ = parse_networks(list(BUILTIN) + list(own))
    more, bad = parse_networks(extra)
    for entry in bad:
        log.warning("Ignoring %s entry %r: not an address or network", CONFIG_KEY, entry)
    return tuple(nets + more)


def networks() -> tuple[Network, ...]:
    """The allowlist this process enforces, read once."""
    global _networks
    if _networks is None:
        _networks = build(configured(), own_addresses())
    return _networks


def _address(host: str) -> Optional[Address]:
    try:
        addr = ipaddress.ip_address(host)  # parses an IPv6 %zone itself
    except ValueError:
        return None
    # An IPv4 peer on a dual-stack socket arrives as ::ffff:a.b.c.d; judge the
    # IPv4 address it is, or 192.168.x.y would slip past every IPv4 rule.
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def allowed(host: Optional[str], nets: Optional[Iterable[Network]] = None) -> bool:
    """Whether a request whose socket peer is `host` may be served."""
    if host is None or host in NO_PEER:
        return True
    addr = _address(host)
    if addr is None:
        # Not an address and not a known no-peer marker: something unexpected
        # is filling in the client. Refuse rather than guess.
        return False
    for net in (networks() if nets is None else nets):
        if addr.version == net.version and addr in net:
            return True
    return False


def refusal_text(host: str) -> str:
    return (
        f"403: this portal only answers this machine, the tailnet and local containers, "
        f"and {host} is none of those.\n"
        "Open it over Tailscale instead. If this device really should be let in, its owner "
        f"can add the address to `{CONFIG_KEY}` in portal.toml and restart the portal.\n"
    )


def _note_refusal(host: str, path: str) -> None:
    now = time.time()
    if now - _refused_logged.get(host, 0.0) < LOG_EVERY_SEC:
        return
    _refused_logged[host] = now
    log.warning("Refused %s from %s: not loopback, tailnet, docker or %s", path, host, CONFIG_KEY)


class LanGuard:
    """ASGI middleware: refuse any HTTP or WebSocket request from outside the
    allowlist before the app sees it. Pure ASGI rather than `@app.middleware`
    so it also covers WebSockets and every mount, and so a refused request
    costs no route resolution, no person lookup and no database read."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        host = client[0] if client else None
        if allowed(host):
            await self.app(scope, receive, send)
            return
        _note_refusal(str(host), scope.get("path", ""))
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = refusal_text(str(host)).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


# --- the second layer: files that are secrets by their name ----------------
#
# If the door above is ever opened wider (an `allow_from` entry, a tunnel
# pointed at the port), the workspace file routes are what a stranger would
# reach for first, and the audit's own proof was `/download/<slug>/.env` and a
# Rails `master.key`. So those routes also refuse, for EVERY caller, the files
# whose name says they are a credential, and anything inside a `.git`
# directory (whose config can carry a token in a remote URL). The preview
# server on 8501 already refuses every dotted path; this is narrower on
# purpose, because the portal's own file viewer is how a person reads their
# workspace, and `.portal/serve.json` or `.claude/` are things they look at.
#
# Not `*.db`: a project's database is the owner's data, and downloading it
# from the file page is the way out of the box they are meant to have.

SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx")
# `.env.example` and friends are documentation, not secrets.
HARMLESS_SUFFIXES = (".example", ".sample", ".template", ".dist")


def is_secret_path(relative: str) -> bool:
    """Whether a workspace-relative path names a file never served over HTTP."""
    parts = [p for p in relative.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    if ".git" in parts[:-1] or parts[-1] == ".git":
        return True
    name = parts[-1].lower()
    if name.endswith(HARMLESS_SUFFIXES):
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    return name.endswith(SECRET_SUFFIXES)
