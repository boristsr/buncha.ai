"""#955: Gotify's deployment-wide target is asked the address question, and its token cannot follow it.

The review's M5 finding, in its two mechanical halves. `settings_runtime.validate_notify_url` had
always refused the *shape* that leaks the app token — a `?token=` query string, `user:pass@` userinfo
(#274, #325) — and nothing else. Two consequences:

* `PUT /settings {"notify_gotify_url": "http://169.254.169.254/…"}` stored. Account-authored
  notification channels had been put under the always-blocked tier by #683; the operator's own Gotify
  URL had never been passed through that guard at all, so the router posted its stored `X-Gotify-Key`
  to a cloud metadata endpoint.
* Changing only the URL keeps the stored token, because an empty secret box means "keep what is
  stored" (#325). A caller holding an admin token or session could therefore point Gotify at a host of
  its own and trigger an event, and that host receives a credential the operator never handed it —
  which is the "secret is never re-read" contract (#325) bypassed through a settings field.

What is pinned here, and what deliberately is **not** changed:

* The always-blocked set is refused at the save, by IP literal and through the mapped-IPv6 and 6to4
  spellings #946 normalises. A **private or loopback** Gotify stays accepted: that is #683's recorded
  exemption for a LAN Gotify, and `allow_private_engine_urls` has never governed notification targets.
* A host move is refused unless the token is written in the same save. A port or path change on the
  same host is not a host move.
* Neither rule runs on the load path. A guard inside `_coerce` would resolve the stored URL at boot and
  on every restated field, so a DNS outage would drop the override with a `runtime_setting_invalid`
  line and boot the router on the environment's value — #390's failure mode, a router that dials
  nothing while looking healthy. The tests below pin that from both ends: a restatement of the live URL
  answers with no lookup at all, and a host that does not resolve is not a refusal here.
"""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Setting
from buncha_ai.settings_runtime import (
    GOTIFY_TOKEN_KEY,
    GOTIFY_URL_KEY,
    get_runtime_overrides,
    load_runtime_settings,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Private literals rather than names: the pair tests are about hosts, and a name here would make every
# case pay a DNS round trip for a host that cannot exist. They are also the targets #683's exemption
# keeps legal, so the pair rule is exercised on addresses this router is allowed to dial.
HOST_A = "http://10.0.0.1:8080"
HOST_B = "http://10.0.0.2:8080"
TOKEN = "app-token-for-host-a"

# Addresses no notification target may dial, in the spellings that used to slip past the tier check
# (#946 normalises the first two; the third is AWS's IMDS over IPv6, which `is_private` permits).
BLOCKED_TARGETS = (
    "http://169.254.169.254/message",
    "http://[::ffff:169.254.169.254]/message",
    "http://100.100.100.200/message",
    "http://[fd00:ec2::254]/message",
    "http://224.0.0.1/message",
)


@pytest.fixture(autouse=True)
def _settings_at_env_defaults():
    """No override rows and the cached instance restored: the Gotify pair is read live on every save."""
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


@pytest.fixture
def admin() -> TestClient:
    client = TestClient(app)
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return client


def _put(client: TestClient, payload: dict):
    return client.put("/admin/api/v1/settings", json=payload)


def _page_save(client: TestClient, fields: dict):
    """One Settings-page save: the CSRF the page just set, then the redirect it answers with."""
    client.get("/settings")
    r = client.post(
        "/settings",
        data={**fields, "csrf_token": client.cookies.get("lr_csrf") or ""},
        follow_redirects=False,
    )
    assert r.status_code == 303, (r.status_code, r.text)
    return client.get(r.headers["location"]).text


def _flash(html: str, category: str) -> str:
    marker = f'class="flash flash-{category}">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _stored(key: str) -> str | None:
    async def _go() -> str | None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Setting, key)
            return None if row is None else row.value_json

    return asyncio.run(_go())


def _live(key: str) -> str:
    return str(getattr(get_settings(), key) or "")


def _seed_pair(client: TestClient) -> None:
    """Gotify on host A with its app token stored, the state an operator would already have."""
    assert _put(client, {GOTIFY_URL_KEY: HOST_A, GOTIFY_TOKEN_KEY: TOKEN}).status_code == 200
    assert _live(GOTIFY_URL_KEY) == HOST_A


# ------------------------------------------------------------------- the always-blocked tier
def test_the_gotify_url_cannot_aim_at_the_always_blocked_set(admin: TestClient):
    """The finding itself: this URL was never passed through the tier guard, on either surface."""
    for target in BLOCKED_TARGETS:
        refused = _put(admin, {GOTIFY_URL_KEY: target})
        assert refused.status_code == 422, f"{target} was accepted: {refused.text}"
        detail = refused.json()["detail"]
        assert "always-blocked" in detail, detail
        assert GOTIFY_URL_KEY in detail, "the refusal must name the key the caller sent (#195)"

        landed = _page_save(admin, {GOTIFY_URL_KEY: target})
        assert "always-blocked" in _flash(landed, "error"), \
            f"{target}: the page tells a different story about the same address than the API does"

    assert _stored(GOTIFY_URL_KEY) is None, "a refused target was persisted"
    assert _live(GOTIFY_URL_KEY) == "", "a refused target was applied to the live settings"


def test_a_private_or_loopback_gotify_is_still_accepted(admin: TestClient):
    """The exemption #683 recorded is untouched: a LAN or same-host Gotify is the common deployment."""
    for target in ("http://127.0.0.1:8080/message", "http://192.168.1.20:8080/message",
                   "http://10.0.0.7:8080/message"):
        assert _put(admin, {GOTIFY_URL_KEY: target}).status_code == 200, \
            f"{target} is private, not always-blocked, and must stay writable"
    assert _live(GOTIFY_URL_KEY).startswith("http://10.0.0.7")


def test_a_host_that_does_not_resolve_is_not_a_refusal_here(admin: TestClient):
    """#390's warning is not a refusal, and this guard must not silently promote it to one.

    `gotify_url_problems` names an unreachable target on the card and on the save that wrote it. A
    refusal would also fire on a *restated* URL during a DNS outage — see the lookup test below — and
    dropping a stored Gotify URL that cannot be looked up is the failure mode this ticket must not
    introduce.
    """
    accepted = _put(admin, {GOTIFY_URL_KEY: "http://gotify-does-not-exist.invalid:8080"})
    assert accepted.status_code == 200, accepted.text
    assert _live(GOTIFY_URL_KEY).endswith(".invalid:8080")


def test_restating_the_live_url_costs_no_lookup_and_is_accepted(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """A whole-card Save posts every visible field (#372), so most writes restate the live URL.

    With the resolver sabotaged, only the guard's own skip can keep such a save working: the address
    question is asked about a URL that *moved*, and nothing else.
    """
    assert _put(admin, {GOTIFY_URL_KEY: HOST_A}).status_code == 200

    def _no_lookup(*args, **kwargs):
        raise AssertionError("a settings save that did not move the URL asked DNS")

    monkeypatch.setattr("buncha_ai.proxy.ssrf.socket.getaddrinfo", _no_lookup)
    assert _put(admin, {GOTIFY_URL_KEY: HOST_A}).status_code == 200, \
        "restating the live Gotify URL resolved it, so a DNS outage would refuse an unrelated save"
    assert _page_save(admin, {GOTIFY_URL_KEY: HOST_A})
    assert _live(GOTIFY_URL_KEY) == HOST_A


# ------------------------------------------------------------------- the URL/token pair
def test_moving_the_host_without_the_token_is_refused_on_both_surfaces(admin: TestClient):
    """The exfiltration door: the token is never read back (#325), so a URL-only save carries it unseen."""
    _seed_pair(admin)

    refused = _put(admin, {GOTIFY_URL_KEY: HOST_B})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert GOTIFY_TOKEN_KEY in detail, \
        "a pair refusal that names one key sends the operator to the wrong box (#208's rule)"
    assert TOKEN not in detail, "the refusal must not quote the stored credential (#195)"

    landed = _page_save(admin, {GOTIFY_URL_KEY: HOST_B, GOTIFY_TOKEN_KEY: ""})
    assert GOTIFY_TOKEN_KEY in _flash(landed, "error"), \
        "the page's empty token box means keep what is stored, so it needs the same sentence"

    assert _live(GOTIFY_URL_KEY) == HOST_A, "a refused host move applied the new URL"
    assert _stored(GOTIFY_URL_KEY) is not None and HOST_A in str(_stored(GOTIFY_URL_KEY))


def test_moving_the_host_with_the_token_in_the_same_save_is_accepted(admin: TestClient):
    """The way through is one save naming both values — the operator paired them deliberately."""
    _seed_pair(admin)
    assert _put(admin, {GOTIFY_URL_KEY: HOST_B, GOTIFY_TOKEN_KEY: "app-token-for-host-b"}).status_code == 200
    assert _live(GOTIFY_URL_KEY) == HOST_B
    stored_token = _stored(GOTIFY_TOKEN_KEY)
    assert stored_token and "app-token-for-host-b" not in stored_token, \
        "the replacement token was stored as plaintext instead of #247's envelope"


def test_the_pair_is_the_host_and_not_the_port_or_path(admin: TestClient):
    """The token is dialled to a host, so moving Gotify within one host is not moving the credential."""
    _seed_pair(admin)
    for target in ("http://10.0.0.1:9000/message", "http://10.0.0.1:8080/gotify",
                   "http://10.0.0.1/message"):
        assert _put(admin, {GOTIFY_URL_KEY: target}).status_code == 200, \
            f"{target} is the same host and must not need the token re-entered"


def test_no_stored_token_means_the_host_is_free_to_move(admin: TestClient):
    """Nothing to exfiltrate: with no credential stored, the URL is an ordinary field."""
    assert _put(admin, {GOTIFY_URL_KEY: HOST_A}).status_code == 200
    assert _put(admin, {GOTIFY_URL_KEY: HOST_B}).status_code == 200
    assert _live(GOTIFY_URL_KEY) == HOST_B


def test_clearing_the_url_override_is_not_a_host_move(admin: TestClient):
    """Reset falls back to the environment. Blank names no host, so no credential follows it anywhere."""
    _seed_pair(admin)
    assert _put(admin, {GOTIFY_URL_KEY: None}).status_code == 200
    assert _live(GOTIFY_URL_KEY) == "", "Reset left the URL applied"
    assert _stored(GOTIFY_TOKEN_KEY) is not None, "Reset of the URL should not touch the token row"


# ------------------------------------------------------------------- the load path stays untouched
def test_the_rules_are_on_the_write_only(admin: TestClient):
    """A row this door would refuse is still this deployment's stored value, and still loads (#372).

    Putting the guard in `_coerce` would make it a load-path rule: boot would drop the override with a
    `runtime_setting_invalid` line and the router would dial the environment's URL instead of the one
    the operator saved. That is #390's failure mode wearing a guard, so the load path is pinned to keep
    answering the same way it always did.
    """
    blocked = "http://169.254.169.254/message"

    async def _seed_row() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Setting, GOTIFY_URL_KEY)
            if row is None:
                row = Setting(key=GOTIFY_URL_KEY, value_json=f'"{blocked}"')
            else:
                row.value_json = f'"{blocked}"'
            session.add(row)
            await session.commit()

    asyncio.run(_seed_row())
    assert _put(admin, {GOTIFY_URL_KEY: blocked}).status_code == 422, \
        "the write door must still refuse the address this row holds"

    overrides = asyncio.run(get_runtime_overrides())
    assert overrides.get(GOTIFY_URL_KEY) == blocked, \
        "a stored target the write door would refuse was dropped from the reported overrides"
    assert asyncio.run(load_runtime_settings()).get(GOTIFY_URL_KEY) == blocked, \
        "boot dropped a stored Gotify URL instead of applying it"


def test_the_rules_are_written_down_for_an_operator():
    """An operator reading the guard section, or the two tooltips, has to learn the pair from one of them."""
    from pathlib import Path

    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert GOTIFY_URL_KEY in security and GOTIFY_TOKEN_KEY in security
    assert "always-blocked" in security

    from buncha_ai import settings_catalog

    url_help = settings_catalog.SETTING_MEANINGS[GOTIFY_URL_KEY]
    token_help = settings_catalog.SETTING_MEANINGS[GOTIFY_TOKEN_KEY]
    assert "always-blocked" in url_help
    assert GOTIFY_TOKEN_KEY.replace("notify_", "") in url_help or "app token" in url_help
    assert "host" in token_help, "the token's own tooltip must say it belongs to a host"
