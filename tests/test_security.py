"""Phase 10 hardening tests (§16.10, §11): SSRF guard, log redaction, the OpenAI error
envelope across /v1, the optional per-key rate cap, and drain-aware readiness.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import tempfile
import time

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from behind_proxy import behind_proxy
from buncha_ai import db as db_module
from buncha_ai import main, models
from buncha_ai.auth.keys import clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.bootstrap import bootstrap_admin
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.logging_config import REDACTED, configure_logging, redact_headers, redact_url
from buncha_ai.main import app
from buncha_ai.models import ClientKey, ConnectMode, KeyPriority, Server, ShareScope, User
from buncha_ai.proxy import ratelimit, ssrf
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.ssrf import validate_engine_url
from buncha_ai.security import hash_password, sha256_hex

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _admin_id() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            return admin.id

    return asyncio.run(_go())


def _create_key(user_id: int) -> str:
    raw = generate_client_key()

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ClientKey(
                user_id=user_id, name="sec-test", key_hash=hash_token(raw),
                key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
            ))
            await session.commit()

    asyncio.run(_go())
    return raw


def _assert_envelope(resp, status: int, code: str | None = None) -> None:
    """Every router-generated /v1 error must be OpenAI-shaped (§7)."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert "error" in body, body
    err = body["error"]
    for key in ("message", "type", "param", "code"):
        assert key in err, err
    assert isinstance(err["message"], str) and err["message"]
    if code is not None:
        assert err["code"] == code, err


# --------------------------------------------------------------------------- log redaction (§11)
def test_redact_headers_masks_sensitive_headers():
    out = redact_headers({
        "Authorization": "Bearer sk-lr-supersecret",
        "x-api-key": "another-secret",
        "Cookie": "lr_session=signed; lr_csrf=token",
        "X-Tunnel-Token": "tun-supersecret",
        "Proxy-Authorization": "Bearer zzz",
        "X-Gotify-Key": "gotify-app-token-ZQxk7",
        "Content-Type": "application/json",
        "X-Request-Id": "keep-me",
    })
    for sensitive in ("Authorization", "x-api-key", "Cookie", "X-Tunnel-Token",
                      "Proxy-Authorization", "X-Gotify-Key"):
        assert out[sensitive] == REDACTED
    # Non-sensitive headers are preserved verbatim.
    assert out["Content-Type"] == "application/json"
    assert out["X-Request-Id"] == "keep-me"


def test_redact_url_drops_credentials_and_query_string():
    """A URL carries a secret in two places, and neither is a header (#274)."""
    assert redact_url("http://enguser:url-pass-7Gm2@127.0.0.1:8151/v1/models") == \
        "http://127.0.0.1:8151/v1/models"
    assert redact_url("http://gotify.test/message?token=gotify-app-token-ZQxk7") == \
        "http://gotify.test/message"
    # What an operator reads is kept: scheme, host, port, path.
    assert redact_url("https://engine.example.com:8080/v1/chat/completions") == \
        "https://engine.example.com:8080/v1/chat/completions"
    # A bare username is a credential too, and an IPv6 host keeps its brackets.
    assert redact_url("http://user@10.0.0.1:8000") == "http://10.0.0.1:8000"
    assert redact_url("http://user:pw@[fe80::1]:8000/v1") == "http://[fe80::1]:8000/v1"


def test_the_request_line_logger_is_quieted_so_urls_are_not_printed():
    """httpx's INFO request line used to print every outbound URL to stdout (#274).

    The router's structlog redactors cannot reach it: the URL is a message string inside a
    third-party logger, not a header map. So `configure_logging()` holds that logger at WARNING —
    asserted here as an emission test, not only as level arithmetic, because a credential leak is
    proven by nothing being written.
    """
    configure_logging("INFO")  # the production call, made from the lifespan
    lines: list[str] = []

    class _Record(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Record()
    for name in ("httpx", "httpx._client"):
        logger = logging.getLogger(name)
        assert logger.getEffectiveLevel() == logging.WARNING, name
        logger.addHandler(handler)
    try:
        logging.getLogger("httpx").info(
            'HTTP Request: POST http://gotify.test/message?token=gotify-app-token-ZQxk7 "HTTP/1.1 200 OK"'
        )
        logging.getLogger("httpx._client").info(
            "HTTP Request: GET http://enguser:url-pass-7Gm2@127.0.0.1:8151/v1/models"
        )
        assert lines == [], f"a URL credential reached the log stream: {lines}"
        # Transport failures still surface: this is a level change, not a silenced logger.
        logging.getLogger("httpx").warning("HTTP Request failed")
        assert lines == ["HTTP Request failed"]
    finally:
        for name in ("httpx", "httpx._client"):
            logging.getLogger(name).removeHandler(handler)


def test_client_keys_are_stored_hashed_not_plaintext():
    _ensure_admin()
    admin_id = _admin_id()
    raw = _create_key(admin_id)

    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(select(ClientKey).where(ClientKey.key_prefix == "sk-lr-test"))).all()

    rows = asyncio.run(_go())
    matches = [r for r in rows if r.key_hash == sha256_hex(raw)]
    assert matches, "the key must be retrievable by its SHA-256 hash"
    row = matches[0]
    assert row.key_hash == sha256_hex(raw)
    # The plaintext secret appears nowhere on the stored row.
    assert raw not in str(row.model_dump())
    assert raw.startswith("sk-lr-")


def test_bootstrap_generated_password_is_not_in_structured_logs(capsys):
    """The ephemeral first-boot password is printed to the console but never logged (§11)."""
    prev_data_dir = os.environ.get("BUNCHA_AI_DATA_DIR")
    # Force the generated-password path: conftest seeds bootstrap creds into the env, so
    # drop them (and any config.yaml) for this isolated run against a fresh empty DB.
    prev_user = os.environ.pop("BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME", None)
    prev_pass = os.environ.pop("BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD", None)
    tmp = tempfile.mkdtemp(prefix="lr_boot_", dir="/tmp/opencode")
    os.environ["BUNCHA_AI_DATA_DIR"] = tmp
    get_settings.cache_clear()
    asyncio.run(db_module.dispose_engine())
    try:
        # Fresh, empty schema so bootstrap takes the generated-password path.
        async def _mk() -> None:
            engine = get_engine()
            async with engine.begin() as conn:
                await conn.run_sync(models.SQLModel.metadata.create_all)

        asyncio.run(_mk())

        with capture_logs() as events:
            asyncio.run(bootstrap_admin())

        generated = [e for e in events if e.get("event") == "bootstrap_admin_generated"]
        assert generated, "expected the generated-password path to run"
        # No structured log event carries the secret under any key.
        assert all("password" not in e for e in events), events
        # It is surfaced once on the console instead.
        assert "ephemeral admin password" in capsys.readouterr().out
    finally:
        asyncio.run(db_module.dispose_engine())
        os.environ["BUNCHA_AI_DATA_DIR"] = prev_data_dir
        if prev_user is not None:
            os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"] = prev_user
        if prev_pass is not None:
            os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"] = prev_pass
        get_settings.cache_clear()
        _ensure_admin()  # restore the shared admin/schema for later tests


# --------------------------------------------------------------------------- SSRF guard (§11)
def test_ssrf_blocks_metadata_even_when_private_allowed():
    # 169.254.169.254 (cloud metadata) is always blocked, regardless of policy.
    with pytest.raises(ValueError):
        validate_engine_url("http://169.254.169.254/latest/meta-data/", allow_private=True)


def test_ssrf_blocks_aws_ipv6_metadata_even_when_private_allowed() -> None:
    """#262: IMDS over IPv6 is refused whatever the operator has set.

    `fd00:ec2::254` is a unique-local address, so Python reports it as *private* and the policy tier
    permits it under the default `allow_private_engine_urls=True` — the same reason a LAN engine is
    permitted. The always-blocked set is therefore the only thing that can refuse it, and the IPv4
    metadata address and the Alibaba one were already refused by name. AWS documents this endpoint
    by address, so it is refused by address too.
    """
    for url in ("http://[fd00:ec2::254]/latest/meta-data/", "https://[fd00:ec2::254]/latest/meta-data/",
                "https://[FD00:EC2::254]/"):  # a literal IPv6 is case-insensitive; the guard must match anyway
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="blocked"):
                validate_engine_url(url, allow_private=allow_private)


def test_ssrf_blocks_only_the_aws_metadata_address_not_the_ula_family() -> None:
    """A neighbour inside `fd00::/8` stays a policy-tier decision.

    A site running its engine on unique-local addressing is exactly what
    `allow_private_engine_urls=True` exists for, so the block has to be the endpoint AWS documents,
    not a subnet that would also swallow someone's LAN. This is the assertion that keeps a future
    "block the whole range" change from silently breaking self-hosted engines.
    """
    validate_engine_url("http://[fd00:ec2::1]:8000", allow_private=True)
    validate_engine_url("http://[fd00:1234:5678::1]:8000", allow_private=True)
    with pytest.raises(ValueError, match="private/loopback"):
        validate_engine_url("http://[fd00:1234:5678::1]:8000", allow_private=False)


def test_ssrf_ipv6_loopback_is_a_policy_tier_decision_not_an_always_block() -> None:
    """#302: `is_reserved` answers True for `::1`, because CPython's IPv6 reserved list starts at
    `::/8` — IANA's "Current Internet" band — and that band contains the loopback address.

    The always-blocked tier is tested first, so before the loopback carve-out an engine bound to the
    IPv6 loopback could not be saved at all, including under the default
    `allow_private_engine_urls=True`, and `http://ip6-localhost:…` — a name present in every Debian
    and Ubuntu `hosts` file — was refused with a message about metadata ranges. The exception is
    loopback alone; the rest of the reserved band is still refused whatever the policy says, and
    `tests/test_engine_guard_revocation.py` pins that boundary against #277's predicate.
    """
    verdict = validate_engine_url("http://[::1]:8000", allow_private=True)
    assert verdict.public is False  # loopback is not "external", so #284 badges nothing
    with pytest.raises(ValueError, match="private/loopback"):
        validate_engine_url("http://[::1]:8000", allow_private=False)


def test_ssrf_always_blocked_names_every_address_the_list_exists_to_catch() -> None:
    """One case per entry, so an edit to the tier cannot quietly decide something else.

    `is_reserved` is why this battery exists: it is not what its name suggests for IPv6, and the
    guard previously let it decide the whole band (#302). Every address here is refused under both
    postures, because this tier ignores what the operator sets.
    """
    for url in (
        "http://169.254.169.254/latest/meta-data/",  # IPv4 link-local, incl. cloud metadata
        "http://[fe80::1]/",  # IPv6 link-local
        "http://100.100.100.200/",  # Alibaba metadata, blocked by name
        "http://[fd00:ec2::254]/latest/meta-data/",  # AWS IMDS over IPv6 (#262)
        "http://[ff02::1]/",  # IPv6 multicast
        "http://224.0.0.5/",  # IPv4 multicast
        "http://0.0.0.0:8000/",  # "this" network
        "http://[::]/",  # IPv6 unspecified, blocked by name
        "http://[::2]/",  # the rest of `::/8`: reserved, and not loopback (#302's boundary)
        "http://240.0.0.1/",  # reserved for future use
        "http://255.255.255.255/",  # broadcast
        "http://[100::1]/",  # discard-only
    ):
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="blocked address"):
                validate_engine_url(url, allow_private=allow_private)


def test_an_ipv6_address_that_carries_an_ipv4_one_is_judged_as_that_ipv4() -> None:
    """#946: `::ffff:a.b.c.d` is not a new public address, and `ipaddress` does not say it is.

    Measured on the defective classifier: `ip_address("::ffff:100.100.100.200") == ip_address(
    "100.100.100.200")` is False, and on that object `is_private`, `is_reserved` and `is_link_local`
    all answer False, because Python tests the IPv6 constants and `::ffff:0:0/104` is neither
    reserved nor link-local there. The always-blocked tier was therefore compared against IPv4 nets
    and IPv4 objects it could never match, so the Alibaba metadata endpoint and the whole
    `0.0.0.0/8` band read as **public** — savable even with `allow_private_engine_urls=false` — while
    glibc dials the embedded IPv4 and the URL works as a pivot into internal space.

    The equivalence is the property, asserted as pairs rather than one case per spelling: whatever the
    plain IPv4 address is, the spelling that carries it has to be the same thing.
    """
    for plain, carrying in (
        ("169.254.169.254", "::ffff:169.254.169.254"),  # IPv4 link-local, incl. cloud metadata
        ("100.100.100.200", "::ffff:100.100.100.200"),  # Alibaba metadata, blocked by name
        ("0.0.0.5", "::ffff:0.0.0.5"),  # "this" network
        ("224.0.0.5", "::ffff:224.0.0.5"),  # IPv4 multicast
        ("255.255.255.255", "::ffff:255.255.255.255"),  # broadcast
        ("240.0.0.1", "::ffff:240.0.0.1"),  # reserved for future use
        ("127.0.0.1", "::ffff:127.0.0.1"),  # loopback: the policy tier, not the block list
        ("10.1.2.3", "::ffff:10.1.2.3"),  # a LAN engine
        ("8.8.8.8", "::ffff:8.8.8.8"),  # genuinely external
    ):
        assert ssrf._address_tier(ipaddress.ip_address(carrying)) == ssrf._address_tier(
            ipaddress.ip_address(plain)
        ), f"{carrying} is judged differently from {plain}"


def test_ssrf_blocks_the_mapped_spelling_of_every_always_blocked_address() -> None:
    """The same battery as above, spelled `::ffff:`, refused whatever the operator sets.

    `100.100.100.200` and `0.0.0.0/8` are the two the ticket measured as passing the guard. The
    metadata address was already refused here by accident — `is_link_local` happens to answer True
    for its mapped form — and stays asserted so a future classifier cannot lose it while fixing the
    others.
    """
    for url in (
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:100.100.100.200]/",
        "http://[::ffff:0.0.0.5]:8000/",
        "http://[::ffff:224.0.0.5]/",
        "http://[::ffff:255.255.255.255]/",
        "http://[::ffff:240.0.0.1]/",
    ):
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="blocked address"):
                validate_engine_url(url, allow_private=allow_private)


def test_a_mapped_private_address_is_still_a_policy_tier_decision() -> None:
    """Normalising must not turn someone's LAN into the block list.

    `::ffff:127.0.0.1` and `::ffff:10.1.2.3` are the private tier, exactly as their IPv4 forms are:
    permitted by the shipped default and refused by the hardening switch. A mapped **public** address
    also keeps #284's answer — `public is True`, so plain HTTP to it is still badged as insecure
    rather than being waved through as internal because the spelling looked exotic.
    """
    for url in ("http://[::ffff:127.0.0.1]:8000", "http://[::ffff:10.1.2.3]:8000"):
        verdict = validate_engine_url(url, allow_private=True)
        assert verdict.public is False, url
        with pytest.raises(ValueError, match="private/loopback"):
            validate_engine_url(url, allow_private=False)
    assert validate_engine_url("http://[::ffff:8.8.8.8]:8000", allow_private=False).public is True


def test_a_6to4_address_is_judged_as_the_ipv4_it_embeds() -> None:
    """The other form the ticket named: `2002:xxxx:xxxx::` carries an IPv4 address in bits 16..47.

    Packets to a 6to4 address reach the anycast relay `192.88.99.1`, which forwards them to that
    embedded address, so `2002:a9fe:a9fe::` is a route to `169.254.169.254` on a deployment with a
    relay. Python reports `2002::/16` as private, which under the shipped default would have permitted
    it — only the embedded address can be classified correctly. A 6to4 address embedding a public IPv4
    stays public, and a relay-less, address-honest 6to4 engine is left alone.
    """
    for url in ("http://[2002:a9fe:a9fe::]/", "https://[2002:6464:64c8::]/"):  # 169.254.169.254, 100.100.100.200
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="blocked address"):
                validate_engine_url(url, allow_private=allow_private)
    assert ssrf._address_tier(ipaddress.ip_address("2002:c0a8:1::")) == "private"  # 192.168.0.1
    assert validate_engine_url("http://[2002:0101:0101::]:8000", allow_private=False).public is True


def test_a_teredo_address_is_not_reclassified_as_the_ipv4_in_its_peer_field() -> None:
    """The guard does not guess about a form whose embedded fields are not the destination.

    Teredo (`2001::/32`) embeds the tunnel server's and the peer's IPv4, and the socket is opened to a
    relay rather than to either of them, so reclassifying `2001::…` as "the private address inside it"
    would refuse machines on an invented answer. This pins that no normalisation happens: the v6 object
    comes back unchanged, and whatever CPython's IPv6 tiers say is what the guard says.
    """
    for spelled in ("2001::", "2001::ffff:7f00:1", "2001:db8::1"):
        ip = ipaddress.ip_address(spelled)
        assert ssrf._classification_address(ip) is ip, spelled


def test_a_refusal_names_both_spellings_when_they_differ() -> None:
    """An operator who typed `[::ffff:169.254.169.254]` has to be told *that* host is the problem.

    A sentence about `169.254.169.254` alone reads like the guard matched the wrong address, and the
    same sentence is what a card, an API field and a notification show (#289's verdict). Both spellings
    appear for exactly as long as they differ, and nothing appears for a plain address.
    """
    with pytest.raises(ValueError) as exc:
        validate_engine_url("http://[::ffff:100.100.100.200]/", allow_private=True)
    detail = str(exc.value)
    assert "100.100.100.200" in detail and "::ffff:100.100.100.200" in detail
    with pytest.raises(ValueError) as exc:
        validate_engine_url("http://100.100.100.200/", allow_private=True)
    assert "embedded in" not in str(exc.value)
    verdict = ssrf.engine_address_verdict("http://[::ffff:0.0.0.5]:8000", allow_private=True)
    assert verdict is not None and verdict.tier == "blocked"
    assert "0.0.0.5" in verdict.reason and "::ffff:0.0.0.5" in verdict.reason
    assert verdict.literal == "::ffff:0.0.0.5"


def test_ssrf_guard_rejects_aws_ipv6_metadata_url_via_api() -> None:
    """The refusal has to land on the create surface: `POST /servers` is `require_user`, so any
    signed-in account can otherwise register the address and make the router dial it itself
    (`admin/servers.py`'s first health check doubles as model discovery)."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={
                "name": "imds6",
                "connect_mode": "direct",
                "engine_url": "http://[fd00:ec2::254]/latest/meta-data/",
            },
        )
        assert r.status_code == 422
        assert "blocked" in r.json()["detail"].lower()


def test_ssrf_blocks_private_and_loopback_when_hardened():
    with pytest.raises(ValueError):
        validate_engine_url("http://127.0.0.1:8000", allow_private=False)
    with pytest.raises(ValueError):
        validate_engine_url("http://10.1.2.3:8000", allow_private=False)
    with pytest.raises(ValueError):
        validate_engine_url("http://192.168.1.5:8000", allow_private=False)


def test_ssrf_allows_private_by_default_for_self_hosted_engines():
    # Default posture: dialing your own loopback / LAN engines is permitted.
    validate_engine_url("http://127.0.0.1:8000", allow_private=True)
    validate_engine_url("http://localhost:8000", allow_private=True)


def test_ssrf_rejects_bad_scheme_and_unresolvable_host():
    with pytest.raises(ValueError):
        validate_engine_url("ftp://127.0.0.1:21", allow_private=True)
    with pytest.raises(ValueError):
        validate_engine_url("not-a-url", allow_private=True)
    with pytest.raises(ValueError):
        validate_engine_url("http://this-host-does-not-exist.invalid:8000", allow_private=True)


def test_ssrf_refuses_a_url_the_transport_cannot_parse() -> None:
    """#260: the guard has to reject what `transport.build_client` would reject.

    A leading-zero IPv4 component is what exposes the split. `urlparse().hostname` hands back the
    string and the guard resolves it with glibc, which reads `0177` as octal — so
    `http://0177.0.0.1:1/v1` resolved to `127.0.0.1`, looked like a permitted private target, and
    was stored. httpx, which is what actually dials the URL, refuses to parse that host at all. The
    guard now asks httpx first, so the disagreement is a 422 instead of a traceback.
    """
    for url in ("http://0177.0.0.1:1/v1", "http://010.0.0.1/v1", "http://012.0.0.1/",
                "http://127.0.0.1:8000:bad"):
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="can dial"):
                validate_engine_url(url, allow_private=allow_private)


def test_ssrf_guard_rejects_undialable_url_via_api_and_stores_no_row() -> None:
    """Before the fix this answered 500 and left the row behind, so the bad argument became a
    server in the list that no health cycle can ever make routable."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "octal", "connect_mode": "direct", "engine_url": "http://0177.0.0.1:1/v1"},
        )
        assert r.status_code == 422, f"expected 422 for an undialable URL, got {r.status_code}"
        assert "can dial" in r.json()["detail"]
        listed = c.get("/admin/api/v1/servers").json()
        assert not [s for s in listed if s["name"] == "octal"], f"no row may survive: {listed}"


def test_discovery_fails_quietly_on_a_row_the_transport_cannot_parse() -> None:
    """A row written straight into the database never passes the guard (its docstring says so), so
    the probe path must absorb the parse failure instead of raising into the health cycle — say
    which server, and never echo a credential. The seeded URL carries userinfo on purpose: #275 is
    about exactly that, and the log line must not repeat it."""
    _ensure_admin()
    owner = _admin_id()
    secret = "sup3r-secret-passphrase"

    async def _seed() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=owner, name="stored-undialable", connect_mode=ConnectMode.direct,
                engine_url=f"http://operator:{secret}@0177.0.0.1:1/v1", share_scope=ShareScope.all,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            assert server.id is not None
            return server.id

    server_id = asyncio.run(_seed())
    try:
        with capture_logs() as events:
            ok = asyncio.run(discover_server(server_id))
        assert ok is False, "a probe that can never succeed is a failed probe"
        named = [e for e in events if e.get("event") == "discovery_undialable_url"]
        assert named, f"the failure must be named: {[e.get('event') for e in events]}"
        assert named[0]["server_id"] == server_id
        assert "Invalid IPv4 address" in str(named[0]["error"]), "the reason must be readable"
        assert not any(secret in str(value) for e in events for value in e.values()), events
    finally:
        async def _drop() -> None:
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, server_id)
                if row is not None:
                    await session.delete(row)
                    await session.commit()

        asyncio.run(_drop())


def test_ssrf_guard_rejects_metadata_url_via_api():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "pivot", "connect_mode": "direct", "engine_url": "http://169.254.169.254/"},
        )
        assert r.status_code == 422
        assert "blocked" in r.json()["detail"].lower()


def test_ssrf_guard_rejects_private_when_hardened_via_api():
    _ensure_admin()
    settings = get_settings()
    prev = settings.allow_private_engine_urls
    settings.allow_private_engine_urls = False
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.post(
                "/admin/api/v1/servers",
                json={"name": "lan", "connect_mode": "direct", "engine_url": "http://127.0.0.1:9/"},
            )
            assert r.status_code == 422
            assert "private" in r.json()["detail"].lower()
    finally:
        settings.allow_private_engine_urls = prev


# --------------------------------------------------------------------------- error envelope (§7)
def test_v1_router_errors_use_the_openai_envelope():
    _ensure_admin()
    clear_key_cache()
    admin_id = _admin_id()
    key = _create_key(admin_id)
    with TestClient(app) as c:
        # 401 — no API key.
        _assert_envelope(c.get("/v1/models"), 401, code="missing_key")

        # 400 — valid key but the body has no 'model'.
        _assert_envelope(
            c.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            ),
            400,
        )

        # 404 — valid key, model hosted by no server.
        _assert_envelope(
            c.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": "no-such-model-xyz", "messages": [{"role": "user", "content": "hi"}]},
            ),
            404,
            code="model_not_found",
        )


# --------------------------------------------------------------------------- rate cap (§11)
def test_rate_limiter_token_bucket_unit():
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_key_per_min
    settings.rate_limit_per_key_per_min = 3
    try:
        for _ in range(3):
            ratelimit.check_key_rate(987654)  # within capacity — no raise
        with pytest.raises(OpenAIAPIError) as exc:
            ratelimit.check_key_rate(987654)
        assert exc.value.status == 429
        assert exc.value.code == "rate_limit_exceeded"
    finally:
        settings.rate_limit_per_key_per_min = prev
        ratelimit.reset_rate_limiter()


def test_rate_limit_returns_429_envelope_on_v1():
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    admin_id = _admin_id()
    key = _create_key(admin_id)
    settings = get_settings()
    prev = settings.rate_limit_per_key_per_min
    settings.rate_limit_per_key_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"Authorization": f"Bearer {key}"}
            first = c.get("/v1/models", headers=headers)
            assert first.status_code == 200
            second = c.get("/v1/models", headers=headers)
            _assert_envelope(second, 429, code="rate_limit_exceeded")
            assert "retry-after" in second.headers
    finally:
        settings.rate_limit_per_key_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


# --------------------------------------------------------------------------- per-address caps (#212)
def test_address_caps_ship_on_for_unauthenticated_traffic_only():
    """The decided defaults (#212): keyless and bad-credential traffic is capped per address out
    of the box, while credentialed traffic is not — one address is often a whole office behind a
    NAT, so that cap is an operator's choice.

    Asserted from the field defaults rather than this process's settings: conftest zeroes both
    knobs so the suite, which presents a single address, cannot throttle itself.
    """
    fields = Settings.model_fields
    assert fields["rate_limit_per_ip_unauth_per_min"].default > 0
    assert fields["rate_limit_per_ip_per_min"].default == 0


def test_unauthenticated_ip_bucket_is_per_address():
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 2
    try:
        for _ in range(2):
            ratelimit.check_unauthenticated_ip_rate("203.0.113.1")  # within capacity
        with pytest.raises(OpenAIAPIError) as exc:
            ratelimit.check_unauthenticated_ip_rate("203.0.113.1")
        assert exc.value.status == 429
        assert exc.value.code == "rate_limit_exceeded_unauth_ip"
        # A second address has its own bucket and is unaffected by the first one being empty.
        ratelimit.check_unauthenticated_ip_rate("203.0.113.2")
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()


def test_refund_returns_the_token_a_valid_credential_paid_for():
    """Charged before the credential lookup, refunded when the key resolves — and the refund
    cannot overfill the bucket, so a valid key cannot be used to bank credit against a flood."""
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 1
    ip = "203.0.113.7"
    try:
        ratelimit.check_unauthenticated_ip_rate(ip)
        with pytest.raises(OpenAIAPIError):
            ratelimit.check_unauthenticated_ip_rate(ip)
        ratelimit.refund_unauthenticated_ip_rate(ip)
        ratelimit.check_unauthenticated_ip_rate(ip)  # the refund restored exactly one token
        ratelimit.refund_unauthenticated_ip_rate(ip)
        ratelimit.refund_unauthenticated_ip_rate(ip)  # ignored beyond capacity
        ratelimit.check_unauthenticated_ip_rate(ip)
        with pytest.raises(OpenAIAPIError):
            ratelimit.check_unauthenticated_ip_rate(ip)
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()


def test_keyless_traffic_is_capped_per_address_on_v1():
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 2
    try:
        with TestClient(app) as c:
            # Keyless requests are charged and still answered 401: the cap bounds the flood, it
            # does not change the answer a single bad request gets.
            for _ in range(2):
                _assert_envelope(c.get("/v1/models"), 401, code="missing_key")
            third = c.get("/v1/models")
            _assert_envelope(third, 429, code="rate_limit_exceeded_unauth_ip")
            assert "retry-after" in third.headers
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_a_valid_key_is_never_capped_by_its_address():
    """The constraint the maintainer added: key-holders must not be throttled for their address.

    With the unauthenticated bucket at capacity 1, repeated credentialed requests still succeed —
    each pays a token before the lookup and gets it back — and the address's bucket is only spent
    once keyless traffic arrives.
    """
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    key = _create_key(_admin_id())
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"Authorization": f"Bearer {key}"}
            for _ in range(4):
                assert c.get("/v1/models", headers=headers).status_code == 200
            _assert_envelope(c.get("/v1/models"), 401, code="missing_key")  # spends the one token
            _assert_envelope(c.get("/v1/models"), 429, code="rate_limit_exceeded_unauth_ip")
            assert c.get("/v1/models", headers=headers).status_code == 200  # still never charged
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_the_key_cap_is_reported_before_the_address_cap():
    """Precedence is a contract (#212): a legitimate client's rejection names its own key's cap."""
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    key = _create_key(_admin_id())
    settings = get_settings()
    prev_key = settings.rate_limit_per_key_per_min
    prev_ip = settings.rate_limit_per_ip_per_min
    settings.rate_limit_per_key_per_min = 1
    settings.rate_limit_per_ip_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"Authorization": f"Bearer {key}"}
            assert c.get("/v1/models", headers=headers).status_code == 200
            _assert_envelope(c.get("/v1/models", headers=headers), 429, code="rate_limit_exceeded")
    finally:
        settings.rate_limit_per_key_per_min = prev_key
        settings.rate_limit_per_ip_per_min = prev_ip
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_authenticated_address_cap_rejects_with_its_own_code():
    """The opt-in knob has a distinct code, so the log can tell a per-IP refusal from a per-key one."""
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    key = _create_key(_admin_id())
    settings = get_settings()
    prev = settings.rate_limit_per_ip_per_min
    settings.rate_limit_per_ip_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"Authorization": f"Bearer {key}"}
            assert c.get("/v1/models", headers=headers).status_code == 200
            second = c.get("/v1/models", headers=headers)
            _assert_envelope(second, 429, code="rate_limit_exceeded_ip")
            assert "retry-after" in second.headers
    finally:
        settings.rate_limit_per_ip_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_forwarded_for_creates_a_bucket_only_when_trusted():
    """A forged `X-Forwarded-For` must not buy a fresh bucket (#212's granularity decision).

    #443 is what makes "trusted" mean something here: the header is read only when the connection
    came from an address in `trusted_proxy_cidrs`. So the two halves are that peer being absent and
    present — with it absent the socket address is the bucket and changing the header escapes
    nothing, and with it present two callers behind one proxy are genuinely two buckets.
    """
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev_unauth = settings.rate_limit_per_ip_unauth_per_min
    prev_proxies = list(settings.trusted_proxy_cidrs)
    settings.rate_limit_per_ip_unauth_per_min = 2
    try:
        settings.trusted_proxy_cidrs = []
        with TestClient(app) as c:
            for _ in range(2):
                _assert_envelope(
                    c.get("/v1/models", headers={"X-Forwarded-For": "203.0.113.1"}),
                    401, code="missing_key",
                )
            # A different forged header is the same socket address, so it is already capped.
            _assert_envelope(
                c.get("/v1/models", headers={"X-Forwarded-For": "198.51.100.9"}),
                429, code="rate_limit_exceeded_unauth_ip",
            )

        settings.trusted_proxy_cidrs = ["203.0.113.9/32"]
        ratelimit.reset_rate_limiter()
        with TestClient(behind_proxy(app, "203.0.113.9")) as c:
            for _ in range(2):
                _assert_envelope(
                    c.get("/v1/models", headers={"X-Forwarded-For": "203.0.113.1"}),
                    401, code="missing_key",
                )
            _assert_envelope(
                c.get("/v1/models", headers={"X-Forwarded-For": "203.0.113.1"}),
                429, code="rate_limit_exceeded_unauth_ip",
            )
            # Behind a real proxy the next client's address is genuinely its own bucket.
            _assert_envelope(
                c.get("/v1/models", headers={"X-Forwarded-For": "198.51.100.9"}),
                401, code="missing_key",
            )
            # And a caller that adds a second entry of its own is still the same bucket: the walk
            # reads from the right, so the address the proxy wrote is the one that was charged.
            _assert_envelope(
                c.get("/v1/models", headers={"X-Forwarded-For": "8.8.8.8, 203.0.113.1"}),
                429, code="rate_limit_exceeded_unauth_ip",
            )
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev_unauth
        settings.trusted_proxy_cidrs = prev_proxies
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_address_cap_renders_the_anthropic_envelope_on_its_door():
    """The cap lives in the shared auth dependency, so the Messages door gets its own shape (#163)."""
    _ensure_admin()
    clear_key_cache()
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 1
    try:
        with TestClient(app) as c:
            headers = {"anthropic-version": "2023-06-01"}
            # That header selects the Anthropic door on this path, so even the 401 is rendered
            # there — the OpenAI envelope assertion would be the wrong shape to expect.
            first = c.get("/v1/models", headers=headers)
            assert first.status_code == 401, first.text  # charged
            assert first.json()["type"] == "error", first.json()
            resp = c.get("/v1/models", headers=headers)
            assert resp.status_code == 429, resp.text
            body = resp.json()
            assert body["type"] == "error", body
            assert body["error"]["type"] == "rate_limit_error", body
            assert "retry-after" in resp.headers
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()


def test_address_bucket_store_is_bounded_and_pruned():
    """The limiter must not become the memory DoS it exists to prevent (#212's memory bound)."""
    ratelimit.reset_rate_limiter()
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 5
    try:
        monkey_bound = 16
        original = ratelimit._MAX_IP_BUCKETS
        ratelimit._MAX_IP_BUCKETS = monkey_bound
        try:
            # Every distinct address gets a bucket; the store must not grow with them. The
            # 429s from re-visiting an exhausted address are expected, not part of the claim.
            for i in range(200):
                with contextlib.suppress(OpenAIAPIError):
                    ratelimit.check_unauthenticated_ip_rate(f"203.0.113.{i % 251}")
            assert ratelimit.ip_bucket_count() <= monkey_bound
        finally:
            ratelimit._MAX_IP_BUCKETS = original

        # A bucket idle past one refill window is full again, so keeping it proves nothing: the
        # prune runs on the way in and bounds the store as addresses churn.
        ratelimit.reset_rate_limiter()
        stale_key = "203.0.113.200"
        ratelimit._unauth_ip_buckets[stale_key] = ratelimit._Bucket(
            tokens=0.0, updated=time.monotonic() - 120.0
        )
        ratelimit.check_unauthenticated_ip_rate("203.0.113.201")
        assert stale_key not in ratelimit._unauth_ip_buckets
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()


# --------------------------------------------------------------------------- readiness / drain (§13)
def test_readyz_reports_draining_while_healthz_stays_ok():
    with TestClient(app) as c:
        assert c.get("/readyz").status_code == 200
        main._state["ready"] = False
        try:
            draining = c.get("/readyz")
            assert draining.status_code == 503
            assert draining.json()["status"] == "draining"
            # Liveness stays healthy during drain so the orchestrator keeps the container.
            assert c.get("/healthz").status_code == 200
        finally:
            main._state["ready"] = True


# --------------------------------------------------------------------------- password hashing via pwdlib (#41)
def test_password_hash_roundtrip_and_rehash_policy():
    from buncha_ai.security import hash_password, needs_rehash, verify_password

    h = hash_password("correct horse battery")
    assert h.startswith("$argon2id$")  # argon2id, unchanged format
    assert verify_password(h, "correct horse battery") is True
    assert verify_password(h, "wrong password") is False
    assert needs_rehash(h) is False  # produced with the current parameters

    # A hash made with weaker parameters is flagged for rehash under the current policy.
    from pwdlib.hashers.argon2 import Argon2Hasher

    weak = Argon2Hasher(time_cost=1, memory_cost=1024, parallelism=1).hash("x")
    assert needs_rehash(weak) is True

    # A malformed stored hash never authenticates and is flagged for refresh (no crash).
    assert verify_password("not-a-real-hash", "x") is False
    assert needs_rehash("not-a-real-hash") is True


def test_existing_argon2_cffi_hashes_stay_valid_after_the_swap():
    """pwdlib[argon2] wraps argon2-cffi with identical parameters, so hashes written before the
    swap verify unchanged and need no rehash — no data migration is required."""
    from argon2 import PasswordHasher

    from buncha_ai.security import needs_rehash, verify_password

    legacy = PasswordHasher(
        time_cost=3, memory_cost=65_536, parallelism=4, hash_len=32
    ).hash("pre-swap-password")
    assert verify_password(legacy, "pre-swap-password") is True
    assert verify_password(legacy, "nope") is False
    assert needs_rehash(legacy) is False


# --------------------------------------------------------------------------- credentials in an engine URL (#275)
_CRED_URL = "http://enguser:url-pass-7Gm2@127.0.0.1:59999"
_DEAD_ENGINE = "http://127.0.0.1:59999"


def test_ssrf_refuses_credentials_in_an_engine_url():
    """`http://user:password@engine` is a stored password, not a host (#275).

    `urlparse` puts the credentials in `username`/`password` and `hostname` silently drops them, so
    the address checks never saw them and the guard passed. The refusal is ahead of the DNS and
    httpx-parsing checks on purpose: a URL that carries a credential is refused without the router
    resolving or dialing anything.
    """
    for url in (_CRED_URL, "https://user:pw@engine.invalid/", "http://user@127.0.0.1:59999",
                # a percent-encoded password is still a password
                "http://u:p%40ss@127.0.0.1:59999"):
        for allow_private in (True, False):
            with pytest.raises(ValueError, match="credentials"):
                validate_engine_url(url, allow_private=allow_private)

    # A URL that merely *looks* unusual still saves: this must not become a blanket "no @ anywhere"
    # rule, or every Basic-auth-shaped host someone once typed becomes undialable.
    validate_engine_url(_DEAD_ENGINE, allow_private=True)
    validate_engine_url("http://127.0.0.1:59999/v1/models", allow_private=True)
    validate_engine_url("http://@127.0.0.1:59999", allow_private=True)  # an empty userinfo is no credential


def test_credentials_are_refused_on_every_save_surface():
    """Four surfaces write an engine URL, and all four call the same guard (#275).

    Asserted per surface because the ticket's leak was the aggregate: the row, the config export,
    the edit record and a notification all carried the password, so a guard that only covered the
    REST API would still leak through the form and the import.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        csrf = c.cookies.get("lr_csrf")

        created = c.post("/admin/api/v1/servers", json={
            "name": "cred-create", "connect_mode": "direct", "engine_url": _CRED_URL,
        })
        assert created.status_code == 422, created.text
        assert "credentials" in created.json()["detail"]
        assert "url-pass-7Gm2" not in created.text, "the refusal must not echo the URL back"

        base = c.post("/admin/api/v1/servers", json={
            "name": "cred-base", "connect_mode": "direct", "engine_url": _DEAD_ENGINE,
        })
        assert base.status_code == 201, base.text  # a plain URL still saves
        sid = base.json()["id"]

        patched = c.patch(f"/admin/api/v1/servers/{sid}", json={"engine_url": _CRED_URL})
        assert patched.status_code == 422, patched.text
        assert "url-pass-7Gm2" not in patched.text
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["engine_url"] == _DEAD_ENGINE

        form_created = c.post("/servers", data={
            "csrf_token": csrf, "name": "cred-form", "connect_mode": "direct",
            "engine_url": _CRED_URL,
        })
        assert "Unsafe engine URL" in form_created.text
        assert "url-pass-7Gm2" not in form_created.text, "the flash must not reprint what was typed"
        assert not any(s["name"] == "cred-form" for s in c.get("/admin/api/v1/servers").json())

        form_edited = c.post(f"/servers/{sid}", data={
            "csrf_token": csrf, "name": "cred-base", "engine_url": _CRED_URL,
            "max_concurrent": "4", "node_type": "auto", "share_scope": "owner",
        })
        assert "Unsafe engine URL" in form_edited.text
        assert "url-pass-7Gm2" not in form_edited.text
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["engine_url"] == _DEAD_ENGINE

        imported = c.post("/admin/api/v1/config", json={"servers": [
            {"name": "cred-import", "connect_mode": "direct", "engine_url": _CRED_URL},
            {"name": "plain-import", "connect_mode": "direct", "engine_url": _DEAD_ENGINE},
        ]})
        assert imported.status_code == 200, imported.text
        counters = imported.json()
        assert counters["servers_created"] == 1 and counters["servers_skipped"] == 1, counters
        exported = c.get("/admin/api/v1/config").json()
        assert [s["name"] for s in exported["servers"] if "cred-" in s["name"]] == ["cred-base"]


# --------------------------------------------------------------------- #398: argon2 off the event loop
@pytest.mark.parametrize(
    "call_name, args",
    [("verify_password_async", ("hash", "password")), ("hash_password_async", ("password",))],
)
def test_password_primitives_do_not_stall_the_event_loop(monkeypatch, call_name, args):
    """#398: at these parameters argon2 costs ~44 ms of C-level work per call, and every route
    handler in this build is `async def`, so a synchronous call pays it on the loop that admits
    inference traffic and relays every stream in flight. One login was about 2.6 requests' worth of
    the router's measured admission CPU.

    The blocker stands in for argon2 so the test measures the *placement* of the work rather than its
    cost: if the primitive were still called directly, the ticker below would not turn while it ran.
    """
    from buncha_ai import security

    def blocker(*_args):
        time.sleep(0.25)
        return True

    monkeypatch.setattr(security, "verify_password", blocker)
    monkeypatch.setattr(security, "hash_password", blocker)
    primitive = getattr(security, call_name)

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        spinning = asyncio.create_task(ticker())
        started = time.monotonic()
        await primitive(*args)
        waited = time.monotonic() - started
        spinning.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await spinning
        return ticks, waited

    ticks, waited = asyncio.run(main())
    assert waited >= 0.2, "the blocking primitive did not actually run"
    # ~25 ticks at 10 ms over a 250 ms call. Half of that means the loop was parked for most of it.
    assert ticks >= 12, f"event loop stalled for the password op: only {ticks} ticks in {waited:.3f}s"


def test_password_work_is_capped_at_three_concurrent(monkeypatch):
    """The GIL is released for this work, so threads genuinely run — and that is also why the
    semaphore exists. #398 measured 16 verifies serial at 178 ms and the same 16 across 4 threads at
    397 ms: the operation is memory-bandwidth-bound (four simultaneous 64 MiB scrubs), so *unbounded*
    concurrency makes every sign-in slower, the operator's included. Capping at three keeps a single
    login cheap while a wrong-password flood is in progress.
    """
    from buncha_ai import security

    running = 0
    peak = 0

    def blocker(*_args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        time.sleep(0.1)
        running -= 1
        return True

    monkeypatch.setattr(security, "verify_password", blocker)

    async def main():
        await asyncio.gather(*(security.verify_password_async("x", "y") for _ in range(12)))
        return peak

    peak_seen = asyncio.run(main())
    assert peak_seen <= 3, f"password work ran {peak_seen}-wide; the cap is 3"
    assert peak_seen > 1, "the primitive is not actually running concurrently"
