"""Trusted proxies (#443): who may name the client address, and which entry of a chain does.

The ruling this file checks (comment 23288 on #443) has three parts, and each has its own guard here:

* `X-Forwarded-For` is read **only** when the TCP peer is an address the operator listed;
* a listed peer's chain is read **from the right**, so the entry a client typed is never the answer;
* there is **no hop-count knob** — nothing in this module can be told "trust the last N entries".

The old `trust_forwarded_for` switch is retired rather than folded: a bool cannot name a proxy, so
there is no successor value for a stored `true` to become, and the boot line says that out loud
instead of letting the request log quietly start naming one address again.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from starlette.datastructures import Headers
from structlog.testing import capture_logs

import live_uvicorn
from behind_proxy import behind_proxy
from buncha_ai import main
from buncha_ai.admin.snippets import client_base_url
from buncha_ai.auth.keys import clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.command import tunnel_ws_url
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, Setting, User
from buncha_ai.net import client_ip, client_scheme, parse_allowlist
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    POSTURE_SETTINGS,
    RETIRED_SETTING_NAMES,
    RETIRED_TRUST_FORWARDED,
    RUNTIME_SETTINGS,
    get_runtime_overrides,
    load_runtime_settings,
    posture_loosening,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
NEW_KEY = "trusted-proxy-key"


# --------------------------------------------------------------------------- the unit rule
class _Peer:
    def __init__(self, host: str | None) -> None:
        self.host = host


class _Request:
    """The two attributes `client_ip` reads off a Request or a WebSocket handshake.

    Starlette's own `Headers` rather than a dict: a dict cannot hold two entries with the same name,
    so a stub built from one can never express the shape #965 is about, and `getlist()` is not a
    method a dict has.
    """

    def __init__(self, peer: str | None, forwarded: str | None = None) -> None:
        self.client = _Peer(peer) if peer is not None else None
        self.headers = (
            Headers({"x-forwarded-for": forwarded}) if forwarded is not None else Headers({})
        )


LOCAL = ["127.0.0.1/32"]
PROXY = ["127.0.0.1/32", "10.0.0.1/32"]


def test_an_unlisted_peer_has_its_forwarded_header_ignored() -> None:
    """The default is empty, and empty means the header is not read at all (#443's first rule)."""
    spoofed = _Request("203.0.113.7", "8.8.8.8")
    assert client_ip(spoofed, trusted_proxies=[]) == "203.0.113.7"
    # Listing a *different* proxy does not make this one's header worth anything either.
    assert client_ip(spoofed, trusted_proxies=["198.51.100.4/32"]) == "203.0.113.7"


def test_a_listed_peers_chain_is_read_from_the_right() -> None:
    """The entry a client typed sits leftmost; the one the proxy saw sits rightmost (#443)."""
    # One proxy listed. Caddy appended the address it accepted this from — `10.0.0.1` — and whatever
    # the caller typed sits to its left. The answer is the append, never the invention.
    assert client_ip(_Request("127.0.0.1", "8.8.8.8, 10.0.0.1"), trusted_proxies=LOCAL) == "10.0.0.1"
    # Two hops, both listed: the walk passes the inner proxy and stops on the caller it saw.
    assert (
        client_ip(_Request("127.0.0.1", "198.51.100.9, 10.0.0.1"), trusted_proxies=PROXY)
        == "198.51.100.9"
    )
    # The forged leftmost entry never wins, however many of them a caller writes.
    assert (
        client_ip(_Request("127.0.0.1", "8.8.8.8, 9.9.9.9, 198.51.100.9"), trusted_proxies=PROXY)
        == "198.51.100.9"
    )
    # And an entry that is not even a proxy but sits rightmost is the answer: the walk stops at the
    # first address it cannot name, which is exactly the one the innermost proxy wrote.
    assert client_ip(_Request("127.0.0.1", "10.0.0.1, 198.51.100.9"), trusted_proxies=PROXY) == (
        "198.51.100.9"
    )


def test_a_chain_of_only_listed_addresses_reports_the_peer() -> None:
    """When every entry is a proxy this router believes, there is no caller to name but the peer."""
    assert client_ip(_Request("127.0.0.1", "10.0.0.1, 127.0.0.1"), trusted_proxies=PROXY) == "127.0.0.1"
    # And a chain that is absent or empty is the same answer, not a crash and not an empty string.
    assert client_ip(_Request("127.0.0.1"), trusted_proxies=PROXY) == "127.0.0.1"
    assert client_ip(_Request("127.0.0.1", ""), trusted_proxies=PROXY) == "127.0.0.1"


def test_an_entry_that_is_not_an_address_is_skipped_not_returned() -> None:
    """`X-Forwarded-For: unknown` must not become the key an address-based control hashes.

    A non-address entry is skipped and the walk continues, because the controls downstream take an
    address: a string they cannot parse is a bucket every such caller shares and an allow-list entry
    that matches nothing.
    """
    assert client_ip(_Request("127.0.0.1", "198.51.100.9, unknown"), trusted_proxies=PROXY) == "198.51.100.9"
    assert client_ip(_Request("127.0.0.1", "unknown"), trusted_proxies=PROXY) == "127.0.0.1"


def test_an_ipv4_mapped_entry_is_decided_by_the_ipv4_list() -> None:
    """A proxy may write `::ffff:a.b.c.d`; a v4 list still covers it (#349's measured behaviour)."""
    assert client_ip(_Request("127.0.0.1", "::ffff:198.51.100.9"), trusted_proxies=PROXY) == (
        "::ffff:198.51.100.9"
    )
    # Listed as a v4 range, the mapped spelling is one of us and the walk moves left.
    assert client_ip(_Request("127.0.0.1", "198.51.100.9, ::ffff:10.0.0.1"), trusted_proxies=PROXY) == (
        "198.51.100.9"
    )


def test_no_knob_exists_for_trusting_a_number_of_hops() -> None:
    """#443 ruled the hop-count shape out: a count fails open the day a CDN is added."""
    import inspect

    from buncha_ai import net

    signature = inspect.signature(net.client_ip)
    assert set(signature.parameters) == {"request", "trusted_proxies"}, (
        "client_ip grew a second trust knob; #443 admits only the peer-address test"
    )
    assert not [name for name in signature.parameters if "hop" in name or "depth" in name]


# --------------------------------------------------------------------------- the settings surface
def test_the_new_key_is_a_validated_address_list_and_the_old_one_is_gone() -> None:
    assert RUNTIME_SETTINGS["trusted_proxy_cidrs"][0] is list
    assert POSTURE_SETTINGS["trusted_proxy_cidrs"] == [], "empty is the hardened value (#443)"
    assert "trust_forwarded_for" not in RUNTIME_SETTINGS, "the switch is retired, not kept alongside"
    assert RETIRED_TRUST_FORWARDED == "trust_forwarded_for"
    assert RETIRED_TRUST_FORWARDED in RETIRED_SETTING_NAMES


def test_a_typo_is_refused_at_the_write_rather_than_matching_nothing() -> None:
    """Same validation as the client IP allow list, for the same reason: a silent typo is a lockout."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        bad = c.put("/admin/api/v1/settings", json={"trusted_proxy_cidrs": ["not-an-ip"]})
        assert bad.status_code == 422
        good = c.put("/admin/api/v1/settings", json={"trusted_proxy_cidrs": ["127.0.0.1", "10.0.0.0/8"]})
        assert good.status_code == 200
        assert good.json()["overrides"]["trusted_proxy_cidrs"] == ["127.0.0.1/32", "10.0.0.0/8"]
        assert get_settings().trusted_proxy_cidrs == ["127.0.0.1/32", "10.0.0.0/8"]
    _clear_setting("trusted_proxy_cidrs")


def test_the_retired_name_is_unknown_to_every_write() -> None:
    """No field, no control, no write: exactly the shape #720's reference promises."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        refused = c.put("/admin/api/v1/settings", json={"trust_forwarded_for": True})
        assert refused.status_code == 422
        assert "Unknown setting" in refused.text
        page = c.get("/settings")
        assert page.status_code == 200
        assert 'name="trust_forwarded_for"' not in page.text
        assert 'name="trusted_proxy_cidrs"' in page.text


def test_a_stored_row_on_the_retired_name_is_said_at_boot_and_dropped() -> None:
    """The one courtesy a deployment gets: the boot line names what changed and what to do.

    #860: the line used to end "…and this row is dropped" while no boot path deleted anything. The
    notice is what an operator reads, so it has to describe the database as well as the log — the row
    is gone after this returns, and the second boot is silent because there is nothing left to say.
    """
    _store_setting(RETIRED_TRUST_FORWARDED, "true")
    try:
        with capture_logs() as logs:
            applied = asyncio.run(load_runtime_settings())
        assert RETIRED_TRUST_FORWARDED not in applied, "a retired name must not reach a live field"
        assert not hasattr(get_settings(), RETIRED_TRUST_FORWARDED)
        lines = [e for e in logs if e.get("event") == "setting_retired"
                 and e.get("key") == RETIRED_TRUST_FORWARDED]
        assert lines, [e.get("event") for e in logs]
        assert "trusted_proxy_cidrs" in lines[0]["note"]
        # #860's assertion, and the half every other `setting_retired` test was missing: the row's
        # final resting place, read back out of the database rather than inferred from the log.
        assert _stored_row(RETIRED_TRUST_FORWARDED) is None, (
            "the boot line says the row is dropped and the row is still there"
        )
        assert RETIRED_TRUST_FORWARDED not in asyncio.run(get_runtime_overrides()), (
            "a retired name survives into the override map, the config export and the Settings page"
        )
        with capture_logs() as again:
            asyncio.run(load_runtime_settings())
        assert not [e for e in again if e.get("event") == "setting_retired"], (
            "the notice repeats on every boot, which is what a row nobody deletes costs"
        )
    finally:
        _clear_setting(RETIRED_TRUST_FORWARDED)


# --------------------------------------------------------------------------- posture (#279 + #443)
def test_adding_a_proxy_is_loosening_and_clearing_one_is_not() -> None:
    """The direction rule for a list: containment, not a value.

    A document that names a peer this router did not believe is the move #279 exists to refuse,
    because that address is what the allow list and the sign-in caps then key on. One that repeats
    or shrinks the list hardens, and must stay importable so a document remains usable as a
    hardening tool.
    """
    settings = get_settings()
    original = list(settings.trusted_proxy_cidrs)
    try:
        settings.trusted_proxy_cidrs = ["127.0.0.1/32"]
        assert posture_loosening("trusted_proxy_cidrs", ["10.0.0.1/32"]) == (
            ["127.0.0.1/32"],
            ["10.0.0.1/32"],
        )
        assert posture_loosening("trusted_proxy_cidrs", ["127.0.0.1/32", "10.0.0.1/32"]) == (
            ["127.0.0.1/32"],
            ["127.0.0.1/32", "10.0.0.1/32"],
        )
        assert posture_loosening("trusted_proxy_cidrs", []) is None
        assert posture_loosening("trusted_proxy_cidrs", ["127.0.0.1/32"]) is None
        assert posture_loosening("trusted_proxy_cidrs", "nonsense") is None, (
            "a value the write itself refuses is reported by that write, not by this rule"
        )
    finally:
        settings.trusted_proxy_cidrs = original


def test_a_document_cannot_add_a_proxy_without_the_acknowledgement() -> None:
    """The whole point of #279, applied to a list: the permission rides on the call, not the file."""
    _ensure_admin()
    settings = get_settings()
    original = list(settings.trusted_proxy_cidrs)
    try:
        settings.trusted_proxy_cidrs = []
        with TestClient(app) as c:
            _login(c)
            doc = {"version": 2, "settings": {"trusted_proxy_cidrs": ["198.51.100.7/32"]}}

            refused = c.post("/admin/api/v1/config?format=json", json=doc)
            assert refused.status_code == 200, refused.text
            assert refused.json()["posture_skipped"] == 1, refused.json()
            assert get_settings().trusted_proxy_cidrs == []

            forced = c.post("/admin/api/v1/config?format=json&acknowledge_posture=true", json=doc)
            assert forced.status_code == 200, forced.text
            assert forced.json()["posture_changed"] == {"trusted_proxy_cidrs": [[], ["198.51.100.7/32"]]}
            assert get_settings().trusted_proxy_cidrs == ["198.51.100.7/32"]

            # Clearing it is tightening, so the same document with an empty list needs no flag.
            hardened = c.post(
                "/admin/api/v1/config?format=json",
                json={"version": 2, "settings": {"trusted_proxy_cidrs": []}},
            )
            assert hardened.json()["posture_skipped"] == 0, hardened.json()
            assert get_settings().trusted_proxy_cidrs == []
    finally:
        settings.trusted_proxy_cidrs = original
        _clear_setting("trusted_proxy_cidrs")  # the acknowledged write stored a row; leave no residue


# --------------------------------------------------------------------------- the door, end to end
def test_the_v1_allow_list_decides_on_the_address_a_listed_proxy_named() -> None:
    """The whole chain a real caller walks: proxy listed, chain right-to-left, allow list applied."""
    key = _ensure_admin_and_key()
    clear_key_cache()
    settings = get_settings()
    original = (list(settings.ip_allowlist), list(settings.trusted_proxy_cidrs))
    try:
        body = {"model": "any-model", "messages": [{"role": "user", "content": "hi"}]}
        auth = {"Authorization": f"Bearer {key}"}
        with TestClient(behind_proxy(app, "203.0.113.9")) as c:
            # Set after startup: the lifespan applies stored rows, and an earlier test in this file
            # leaves a `trusted_proxy_cidrs` row behind on purpose.
            settings.ip_allowlist = parse_allowlist("10.0.0.0/8")
            settings.trusted_proxy_cidrs = ["203.0.113.9/32"]
            # The proxy named an address inside the allow list: admitted as far as routing.
            allowed = c.post(
                "/v1/chat/completions", json=body, headers={**auth, "X-Forwarded-For": "10.5.5.5"}
            )
            assert allowed.status_code == 404, allowed.text
            assert allowed.json()["error"]["code"] == "model_not_found"

            # A caller that adds its own leftmost entry gets the address the proxy saw, not its own.
            spoofed = c.post(
                "/v1/chat/completions", json=body,
                headers={**auth, "X-Forwarded-For": "8.8.8.8, 10.5.5.5"},
            )
            assert spoofed.status_code == 404, "a forged leftmost entry must not decide the caller"

            # And one the proxy names outside the range is refused on that address.
            denied = c.post(
                "/v1/chat/completions", json=body, headers={**auth, "X-Forwarded-For": "9.9.9.9"}
            )
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "ip_not_allowed"
    finally:
        settings.ip_allowlist, settings.trusted_proxy_cidrs = original
        clear_key_cache()


def test_an_unlisted_peer_cannot_choose_the_address_the_allow_list_checks() -> None:
    """The same request, from a peer nobody listed: the header is inert, so the peer is refused."""
    key = _ensure_admin_and_key()
    clear_key_cache()
    settings = get_settings()
    original = (list(settings.ip_allowlist), list(settings.trusted_proxy_cidrs))
    try:
        settings.ip_allowlist = parse_allowlist("10.0.0.0/8")
        settings.trusted_proxy_cidrs = ["203.0.113.9/32"]
        body = {"model": "any-model", "messages": [{"role": "user", "content": "hi"}]}
        with TestClient(behind_proxy(app, "198.51.100.2")) as c:
            resp = c.post(
                "/v1/chat/completions", json=body,
                headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": "10.5.5.5"},
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "ip_not_allowed", (
                "an unlisted peer's header was read, which is the bug #443 closes"
            )
    finally:
        settings.ip_allowlist, settings.trusted_proxy_cidrs = original
        clear_key_cache()


# --------------------------------------------------------------------------- the launch
def test_the_launch_turns_uvicorns_forwarded_header_middleware_off(monkeypatch) -> None:
    """`proxy_headers=False` is where the router's rule stops competing with uvicorn's (#982).

    uvicorn ships `proxy_headers=True`. Its middleware rewrites `scope["client"]` from
    `X-Forwarded-For` whenever the TCP peer is in `forwarded_allow_ips` (default `127.0.0.1,::1`), and it
    runs before this app sees the request — so behind a same-host proxy an empty `trusted_proxy_cidrs`
    would still believe a caller's header, and TestClient cannot observe that because no uvicorn is in
    the loop. Asserted the way #268 and #281 assert their launch arguments: call `serve()` with
    `uvicorn.run` captured.
    """
    captured: dict[str, Any] = {}

    def fake_run(target: str, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(main.uvicorn, "run", fake_run)
    main.serve()

    assert captured["proxy_headers"] is False, (
        "uvicorn's default is True, which rewrites the peer from X-Forwarded-For for a loopback "
        "connection and defeats `net.client_ip`'s rule (#443)"
    )
    # The suite's own servers launch the same way, so no test can pass on middleware behaviour the
    # shipped launch does not have.
    assert live_uvicorn.UVICORN_LAUNCH == {"proxy_headers": False}


@pytest.mark.asyncio
async def test_a_forged_header_from_loopback_does_not_become_the_client_address() -> None:
    """End-to-end proof of the flag above: four requests, one answer, `127.0.0.1`.

    Measured on uvicorn 0.54.0 with the flag left at its default, against a loopback bind and an empty
    `trusted_proxy_cidrs`: `X-Forwarded-For: 8.8.8.8` reached `net.client_ip` as `8.8.8.8`, and
    `X-Forwarded-For: unknown` reached it as the string `unknown` — an address the IP allow list decides
    on and the rate buckets key on, both typed by the caller. With the flag off all four read the peer.
    """
    seen: list[str] = []

    async def probe(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await send({"type": "http.response.start", "status": 405, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        answer = client_ip(Request(scope), trusted_proxies=[]) or ""
        seen.append(answer)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps({"client_ip": answer}).encode()})

    live = await live_uvicorn.start(probe, lifespan="off")  # type: ignore[arg-type]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{live.port}", timeout=10.0) as c:
            for forwarded in (None, "8.8.8.8", "8.8.8.8, 127.0.0.1", "unknown"):
                headers = {} if forwarded is None else {"X-Forwarded-For": forwarded}
                assert (await c.get("/", headers=headers)).json()["client_ip"] == "127.0.0.1", (
                    f"a caller's {forwarded!r} became the client address through uvicorn's middleware"
                )
    finally:
        await live_uvicorn.stop(live)

    assert seen == ["127.0.0.1"] * 4


# --------------------------------------------------------------------------- the scheme half (#982)
class _ProtoRequest:
    """A request with the three attributes the public-URL builders read."""

    def __init__(self, peer: str | None, proto: str | None, scheme: str = "http") -> None:
        self.client = _Peer(peer) if peer is not None else None
        self.headers = {"x-forwarded-proto": proto} if proto is not None else {}
        self.url = type("Url", (), {"scheme": scheme, "netloc": "router.test"})()


def test_the_scheme_follows_the_same_list_as_the_address() -> None:
    """`X-Forwarded-Proto` is worth what the operator's proxy is worth, and no more (#982)."""
    assert client_scheme(_ProtoRequest("127.0.0.1", "https"), trusted_proxies=LOCAL) == "https"
    assert client_scheme(_ProtoRequest("203.0.113.7", "https"), trusted_proxies=LOCAL) == "http"
    assert client_scheme(_ProtoRequest("127.0.0.1", "https"), trusted_proxies=[]) == "http"
    # Right-to-left, like the address: the entry the listed proxy itself saw.
    assert client_scheme(_ProtoRequest("127.0.0.1", "http, https"), trusted_proxies=LOCAL) == "https"
    # A value that is not a scheme is skipped, not advertised.
    assert client_scheme(_ProtoRequest("127.0.0.1", "unknown"), trusted_proxies=LOCAL) == "http"
    # The connection's own scheme still answers, including a socket's `wss`.
    assert client_scheme(_ProtoRequest("203.0.113.7", None, "wss"), trusted_proxies=LOCAL) == "https"


def test_the_public_urls_advertise_a_listed_proxys_scheme() -> None:
    """The https in a copied-out snippet has to come from the proxy, not from whoever typed it.

    uvicorn used to rewrite `request.url.scheme` from `X-Forwarded-Proto` for any peer in its
    `forwarded_allow_ips` (loopback by default). Turning that middleware off would have made every
    TLS-fronted deployment with a blank `public_url` hand out `http://` bases and `ws://` tunnel URLs,
    so both builders read `net.client_scheme` instead (#982).
    """
    settings = get_settings()
    original = (list(settings.trusted_proxy_cidrs), settings.public_url)
    try:
        settings.public_url = ""
        settings.trusted_proxy_cidrs = ["127.0.0.1/32"]
        assert client_base_url(settings, _ProtoRequest("127.0.0.1", "https")) == "https://router.test"
        assert tunnel_ws_url(settings, _ProtoRequest("127.0.0.1", "https")).startswith("wss://router.test")
        assert client_base_url(settings, _ProtoRequest("203.0.113.7", "https")) == "http://router.test"
        assert tunnel_ws_url(settings, _ProtoRequest("203.0.113.7", "https")).startswith("ws://router.test")
    finally:
        settings.trusted_proxy_cidrs, settings.public_url = original


# --------------------------------------------------------------------------- fixtures
def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    response = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _ensure_admin() -> None:
    """Create the schema and the bootstrap admin the pages sign in as."""

    async def work() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if existing is None:
                session.add(
                    User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                )
                await session.commit()

    asyncio.run(work())


def _ensure_admin_and_key() -> str:
    """Return a live client key owned by the admin, re-pointing an existing row when there is one."""
    _ensure_admin()

    async def work() -> str:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            raw = generate_client_key()
            existing = (await session.exec(select(ClientKey).where(ClientKey.name == NEW_KEY))).first()
            if existing is not None:
                existing.key_hash = hash_token(raw)
                existing.key_prefix = key_prefix(raw)
                existing.revoked_at = None
                session.add(existing)
                await session.commit()
                return raw
            session.add(
                ClientKey(
                    user_id=admin.id,
                    name=NEW_KEY,
                    key_hash=hash_token(raw),
                    key_prefix=key_prefix(raw),
                )
            )
            await session.commit()
            return raw

    return asyncio.run(work())


def _store_setting(key: str, value: str) -> None:
    """Write a stored settings row the way the runtime stores one: `value_json` holds the JSON."""

    async def work() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(Setting).where(Setting.key == key))).first()
            if row is None:
                row = Setting(key=key, value_json=value)
            else:
                row.value_json = value
            session.add(row)
            await session.commit()

    asyncio.run(work())


def _clear_setting(key: str) -> None:
    async def work() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(Setting).where(Setting.key == key))).first()
            if row is not None:
                await session.delete(row)
                await session.commit()

    asyncio.run(work())


def _stored_row(key: str) -> Setting | None:
    """The stored row under `key`, or None — read straight from the table, not through the runtime.

    #860's whole complaint is that a notice about the database was only ever checked against the log,
    so the check that closes it has to read the database.
    """

    async def work() -> Setting | None:
        async with get_session_factory()() as session:
            return (await session.exec(select(Setting).where(Setting.key == key))).first()

    return asyncio.run(work())
