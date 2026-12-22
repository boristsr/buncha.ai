"""#279: a config document may not loosen the three settings that are security posture.

`GET /config` exports the runtime settings this router runs with, so replaying one box's export onto
another box used to take its protections off inside a call that answers 200. Three keys are posture
rather than tuning — whether cookies carry `Secure`, whether a direct-mode engine may aim at a private
address, which front proxies may name the client address with `X-Forwarded-For` (#443) — and the
direction matters: `cookie_secure` is safer on, the other two are safer closed, which is why the
hardened value is stated per key instead of as one "false is safer" rule. Since #443 the third key is a
list rather than a switch, so "closed" there is an empty list and "open" is any entry this router did
not already name — which is why this file states the lax value per key too.

What this suite pins is the shape of the refusal and the shape of the exception to it:

* a **laxing** row is refused, counted as `posture_skipped`, logged by name with both values, and the
  rest of the document still applies — one refused key never fails an import (§10.2);
* **tightening** is never refused, and a row whose value already matches this router changes nothing,
  which is what keeps one document both a hardening tool and an idempotent re-import;
* `?acknowledge_posture=true` on the call applies the move and announces it three ways — the response
  with each key's old and new value, a `config_posture_changed` log line, a notification event —
  because a fleet-wide push that turned a protection off should be visible to more than the account
  that ran it;
* the acknowledgement lives on the call, never in the document, so permission to loosen does not
  travel with the artifact it loosens;
* the operator's own write paths keep both directions, because there the operator is deciding about
  the router in front of them, and the Settings page says all of this on a card of its own;
* the first-boot seed of a fresh box is not an import from elsewhere, so nothing is refused there.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai import settings_catalog
from buncha_ai.admin.config_io import _apply_settings, import_result, seed_config_from_yaml
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.notify import ConfigPostureChanged
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    POSTURE_RULE,
    POSTURE_SETTINGS,
    RUNTIME_SETTINGS,
    posture_loosening,
    posture_refusal,
    reset_runtime_settings,
    set_runtime_setting,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
REPO = Path(__file__).resolve().parents[1]

# The three keys, with the value that opens each protection and the value that closes it. Stated as
# pairs because the direction is what the rule is about, and reading it out of `POSTURE_SETTINGS` in
# every test would make the test and the code say the same thing without proving anything.
LAX_ON = "allow_private_engine_urls"   # on: an engine may aim at a private address
LAX_ON2 = "trusted_proxy_cidrs"        # named: a proxy's forwarded chain is believed (#443)
LAX_OFF = "cookie_secure"              # off: cookies cross plain HTTP

# What "open" looks like per key. Two of the three are switches; the third became a list when #443
# retired `trust_forwarded_for`, so the lax direction is stated here rather than derived as
# `not hardened` — which is exactly the assumption this file must not make about every posture key.
LAX_VALUE: dict[str, Any] = {
    LAX_ON: True,
    LAX_ON2: ["203.0.113.7/32"],
    LAX_OFF: False,
}


@pytest.fixture
def notify_bus(monkeypatch):
    """A notification bus whose provider records everything delivered (#243's pattern)."""
    captured: list = []

    class Capture:
        name = "capture"

        async def send(self, event) -> None:
            captured.append(event)

    bus = NotificationManager()
    bus.register(Capture())  # type: ignore[arg-type]
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)

    class Bus:
        events = captured

        def drain(self) -> int:
            return asyncio.run(bus.drain())

    return Bus()


def _ensure_admin() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def _import(client: TestClient, doc: dict, *, acknowledge: bool = False) -> dict:
    url = "/admin/api/v1/config?format=json"
    if acknowledge:
        url += "&acknowledge_posture=true"
    r = client.post(url, json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _clean_settings() -> None:
    asyncio.run(reset_runtime_settings())


# --------------------------------------------------------------------------- the registry and the rule
def test_the_posture_registry_names_exactly_the_three_keys_the_ticket_names():
    """The ticket names three keys; a fourth key claiming to be posture would widen the refusal."""
    assert set(POSTURE_SETTINGS) == {LAX_OFF, LAX_ON, LAX_ON2}
    for key in POSTURE_SETTINGS:
        # Posture only means anything for a key an import can actually write.
        assert key in RUNTIME_SETTINGS, key
        # And the registry's type is the value's own type: two keys are switches and, since #443, one
        # is a list. A consumer that reads `RUNTIME_SETTINGS[key][0]` as always-bool is the bug this
        # line exists to catch.
        assert RUNTIME_SETTINGS[key][0] is type(POSTURE_SETTINGS[key]), key


def test_the_hardened_value_is_stated_per_key_because_the_directions_differ():
    """`cookie_secure` is safer on; the other two are safer closed — one blanket rule would be wrong."""
    assert POSTURE_SETTINGS["cookie_secure"] is True
    assert POSTURE_SETTINGS[LAX_ON] is False
    assert POSTURE_SETTINGS[LAX_ON2] == [], "#443: an empty list believes no forwarded chain"
    # The hardened value of each key is the value a hardened deployment's docs tell you to set.
    docs = (REPO / "docs" / "security.md").read_text(encoding="utf-8")
    assert "BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false" in docs
    assert "BUNCHA_AI_COOKIE_SECURE=true" in docs


def test_the_rule_names_the_force_switch_and_survives_into_the_refusal():
    """One sentence, shared by the log line, the counters and the docs (#243's pattern)."""
    assert "?acknowledge_posture=true" in POSTURE_RULE
    assert "#279" in POSTURE_RULE
    refusal = posture_refusal(LAX_OFF, current=True, proposed=False)
    assert "cookie_secure" in refusal and "True" in refusal and "False" in refusal
    assert "?acknowledge_posture=true" in refusal
    assert POSTURE_RULE in refusal


def test_loosening_is_read_as_a_direction_not_as_a_value():
    """Every case the importer has to get right, in one place: which moves are moves at all."""
    # Not posture: nothing to refuse.
    assert posture_loosening("server_name", "renamed") is None
    assert posture_loosening("queue_global_depth", False) is None
    for key, hardened in POSTURE_SETTINGS.items():
        lax = LAX_VALUE[key]
        live = getattr(get_settings(), key)
        current = list(live) if isinstance(hardened, list) else bool(live)
        # A value that already matches this router is not a move — that is what makes a re-import a
        # no-op rather than a refusal.
        assert posture_loosening(key, current) is None
        # A move to the hardened value is tightening, never refused.
        if hardened != current:
            assert posture_loosening(key, hardened) is None
        # A move away from it is the refusal, reported as the pair it moved between.
        if lax != current:
            assert posture_loosening(key, lax) == (current, lax), key
        # A document that spells a switch as a string is judged the same way as one that does not.
        # Only the bool keys have a string spelling: a list is a list in YAML and in JSON alike.
        if isinstance(hardened, bool) and lax != current:
            assert posture_loosening(key, str(lax).lower()) == (current, lax), key
    # A list that names a subset of what this box already names narrows who may name a client
    # address, so it is hardening even though it is neither empty nor the current value (#443).
    try:
        get_settings().trusted_proxy_cidrs = ["127.0.0.1/32", "10.0.0.1/32"]
        assert posture_loosening(LAX_ON2, ["127.0.0.1/32"]) is None
        assert posture_loosening(LAX_ON2, ["198.51.100.7/32"]) == (
            ["127.0.0.1/32", "10.0.0.1/32"],
            ["198.51.100.7/32"],
        )
    finally:
        get_settings().trusted_proxy_cidrs = list(POSTURE_SETTINGS[LAX_ON2])
    # An un-coercible value is the write's own error to report, not this rule's.
    assert posture_loosening(LAX_OFF, {"not": "a bool"}) is None


# --------------------------------------------------------------------------- the refusal
def test_a_laxing_row_is_refused_while_the_rest_of_the_document_applies():
    """The core of the ticket: a hardened box must not lose a protection from somebody's export.

    One refused key must not fail the import (§10.2), so the assertion is two-sided — the protection
    stays and the harmless row lands — otherwise "refused" could mean "the document errored".
    """
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))  # this box refuses private engine addresses
        with TestClient(app) as c:
            _login(c)
            with capture_logs() as logs:
                result = _import(c, {"settings": {LAX_ON: True, "server_name": "renamed"}})

            assert result["posture_skipped"] == 1
            assert result["posture_applied"] == 0
            assert result["posture_changed"] == {}
            assert result["settings"] == 1, "the refused row must not be counted as applied"
            assert get_settings().allow_private_engine_urls is False, "the protection moved anyway"
            assert get_settings().server_name == "renamed", "the rest of the document did not apply"

            skips = [e for e in logs if e["event"] == "config_posture_skipped"]
            assert [e["key"] for e in skips] == [LAX_ON]
            assert skips[0]["current"] is False and skips[0]["proposed"] is True
            assert skips[0]["acknowledged"] is False
            assert "#279" in skips[0]["reason"] and "?acknowledge_posture=true" in skips[0]["reason"]
            assert not [e for e in logs if e["event"] == "config_posture_changed"]
    finally:
        _clean_settings()


def test_a_laxing_cookie_row_is_refused_by_the_importer_too():
    """`cookie_secure` is refused on the same path, asserted without an HTTP round trip.

    Turning it on makes every signed cookie `Secure`, and TestClient speaks plain HTTP, so the CSRF
    cookie stops coming back and a later request in the same client answers 403 — the protection
    itself is what breaks the test. `_apply_settings` is the whole rule, so the third key is proven
    there rather than worked around here.
    """
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_OFF, True))
        result = import_result(model_sections=False)
        with capture_logs() as logs:
            asyncio.run(_apply_settings({LAX_OFF: False, "server_name": "renamed"}, result))
        assert result["posture_skipped"] == 1 and result["settings"] == 1
        assert get_settings().cookie_secure is True
        assert get_settings().server_name == "renamed"
        assert [e["key"] for e in logs if e["event"] == "config_posture_skipped"] == [LAX_OFF]
    finally:
        _clean_settings()


def test_every_laxing_row_is_refused_by_name_and_none_of_the_protections_moves():
    """Several lax rows in one document: each is refused and reported, so the operator can fix the file."""
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))
        assert get_settings().trusted_proxy_cidrs == []  # the shipped default is already hardened
        with TestClient(app) as c:
            _login(c)
            with capture_logs() as logs:
                result = _import(c, {"settings": {
                    LAX_ON: True, LAX_ON2: list(LAX_VALUE[LAX_ON2]),
                    "server_name": "still-applied",
                }})

            assert result["posture_skipped"] == 2
            assert result["settings"] == 1
            assert get_settings().allow_private_engine_urls is False
            assert get_settings().trusted_proxy_cidrs == []
            assert get_settings().server_name == "still-applied"
            assert sorted(e["key"] for e in logs
                          if e["event"] == "config_posture_skipped") == sorted([LAX_ON, LAX_ON2])
    finally:
        _clean_settings()


# --------------------------------------------------------------------------- what is *not* refused
def test_a_hardening_document_needs_no_acknowledgement():
    """Pushing a hardened baseline out to a fleet is the ordinary case, and must stay frictionless."""
    _ensure_admin()
    _clean_settings()
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"settings": {LAX_OFF: True, LAX_ON: False, LAX_ON2: []}})
            assert result["posture_skipped"] == 0
            assert result["posture_applied"] == 0, "a tightening is not a posture move, just a write"
            assert result["settings"] == 3
            assert get_settings().cookie_secure is True
            assert get_settings().allow_private_engine_urls is False
            assert get_settings().trusted_proxy_cidrs == []
    finally:
        _clean_settings()


def test_settings_are_applied_before_the_servers_the_same_document_declares():
    """Ordering is a security property: hardening the guard in a document bounds that document's servers.

    `allow_private_engine_urls=false` is tightening, so it lands without the acknowledgement, and the
    private-address engine in the same entry list is then refused by the guard as it now stands.
    """
    _ensure_admin()
    _clean_settings()
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {
                "settings": {LAX_ON: False},
                "servers": [
                    {"name": "private-aim", "connect_mode": "direct",
                     "engine_url": "http://127.0.0.1:9/"},
                ],
            })
            assert result["settings"] == 1 and result["posture_skipped"] == 0
            assert get_settings().allow_private_engine_urls is False
            assert result["servers_created"] == 0 and result["servers_skipped"] == 1, result
    finally:
        _clean_settings()


def test_reimporting_the_same_document_changes_nothing():
    """§10.2's idempotence survives the posture rule: a value already equal is not a refusal."""
    _ensure_admin()
    _clean_settings()
    try:
        doc = {"settings": {LAX_ON: False, LAX_ON2: [], "server_name": "twice"}}
        with TestClient(app) as c:
            _login(c)
            first = _import(c, doc)
            assert first["posture_skipped"] == 0
            second = _import(c, doc)
            assert second["posture_skipped"] == 0 and second["posture_applied"] == 0
            assert get_settings().allow_private_engine_urls is False
            assert get_settings().trusted_proxy_cidrs == []
    finally:
        _clean_settings()


def test_the_acknowledgement_lives_on_the_call_not_in_the_document():
    """A `acknowledge_posture` key inside the document is a settings row nobody asked for.

    The refusal exists so permission to loosen cannot travel with the artifact; if the document could
    grant it, the whole rule would be decorative. `PUT /settings` rejects unknown keys, and the
    importer skips an unknown one without applying anything — neither reads it as consent.
    """
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"settings": {
                LAX_ON: True, "acknowledge_posture": True, "posture_ack": True,
            }})
            assert result["posture_skipped"] == 1 and result["posture_applied"] == 0
            assert get_settings().allow_private_engine_urls is False
            assert "acknowledge_posture" not in c.get("/admin/api/v1/settings").json()["overrides"]
            refused = c.put("/admin/api/v1/settings", json={"acknowledge_posture": True})
            assert refused.status_code == 422
    finally:
        _clean_settings()


# --------------------------------------------------------------------------- the forced path
def test_forcing_applies_the_move_and_reports_the_values_it_moved_between():
    """The scripted caller learns its change landed from the response, not from a diff later."""
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))
        with TestClient(app) as c:
            _login(c)
            with capture_logs() as logs:
                result = _import(c, {"settings": {LAX_ON: True}}, acknowledge=True)

            assert result["posture_applied"] == 1
            assert result["settings"] == 1, "a forced posture row is also a settings row"
            assert result["posture_skipped"] == 0
            assert result["posture_changed"] == {LAX_ON: [False, True]}, result
            assert get_settings().allow_private_engine_urls is True
            changed = [e for e in logs if e["event"] == "config_posture_changed"]
            assert len(changed) == 1
            assert changed[0]["key"] == LAX_ON
            assert changed[0]["current"] is False and changed[0]["proposed"] is True
            assert changed[0]["acknowledged"] is True
            assert not [e for e in logs if e["event"] == "config_posture_skipped"]
    finally:
        _clean_settings()


def test_a_forced_move_is_announced_on_the_notification_bus_with_its_actor(notify_bus):
    """A fleet-wide push that turned a protection off must be visible beyond the account that ran it."""
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"settings": {LAX_ON: True, LAX_ON2: list(LAX_VALUE[LAX_ON2])}},
                             acknowledge=True)
        assert result["posture_applied"] == 2
        notify_bus.drain()
        events = [e for e in notify_bus.events if isinstance(e, ConfigPostureChanged)]
        assert len(events) == 1, notify_bus.events
        payload = events[0].payload()
        assert payload["acknowledged"] is True
        assert payload["actor_name"] == ADMIN_USER
        # Not a set of tuples: #443 made one posture value a list, which is unhashable, and the
        # notification has to carry the real list rather than a truthiness of it — an operator
        # reading this alert needs to see which proxy was added.
        assert sorted(payload["changes"], key=lambda c: str(c["key"])) == [
            {"key": LAX_ON, "from": False, "to": True},
            {"key": LAX_ON2, "from": [], "to": ["203.0.113.7/32"]},
        ]
        headline = events[0].headline()
        assert ADMIN_USER in headline and LAX_ON in headline
        assert events[0].event_name == "config_posture_changed"
    finally:
        _clean_settings()


def test_a_refused_move_notifies_nothing(notify_bus):
    """Nothing moved, so there is nothing to announce — a warning about a no-op is worse than silence."""
    _ensure_admin()
    _clean_settings()
    try:
        asyncio.run(set_runtime_setting(LAX_ON, False))
        with TestClient(app) as c:
            _login(c)
            _import(c, {"settings": {LAX_ON: True}})
        notify_bus.drain()
        assert [e for e in notify_bus.events if isinstance(e, ConfigPostureChanged)] == []
    finally:
        _clean_settings()


def test_the_event_is_not_gated_by_a_per_type_switch():
    """The operator forced the move, so no per-event switch could honestly silence it (#290's shape)."""
    from buncha_ai.notify.manager import _EVENT_FLAGS

    assert "config_posture_changed" not in _EVENT_FLAGS


# --------------------------------------------------------------------------- the operator's own paths
def test_the_operators_own_write_paths_still_take_either_direction():
    """The rule is scoped to the importer: deciding about this router is the operator's call.

    Both the REST write and the page's form must still loosen a key, or #279 would have moved the
    decision to the API rather than guarded one path into it — and an operator mid-incident needs the
    door open without a flag.
    """
    _ensure_admin()
    _clean_settings()
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.put("/admin/api/v1/settings",
                      json={LAX_ON2: list(LAX_VALUE[LAX_ON2]), LAX_OFF: False})
            assert r.status_code == 200, r.text
            assert get_settings().trusted_proxy_cidrs == LAX_VALUE[LAX_ON2]
            assert get_settings().cookie_secure is False
            saved = c.post("/settings", data={"csrf_token": c.cookies.get("lr_csrf"),
                                              LAX_ON: "true"}, follow_redirects=False)
            assert saved.status_code == 303
            assert get_settings().allow_private_engine_urls is True
    finally:
        _clean_settings()


# --------------------------------------------------------------------------- the first-boot seed
def test_a_fresh_boxs_own_config_file_is_not_refused():
    """The seed file is written on the machine it seeds, so it gets no acknowledgement and no refusal.

    A fresh box's environment is lax (`cookie_secure=false` here, private engine URLs allowed), so a
    row naming that same lax value is not a move at all and every key the file names still lands.
    """
    _ensure_admin()
    _clean_settings()
    cfg_file = get_settings().config_yaml_path
    wrote = not cfg_file.exists()
    cfg_file.write_text(
        f"settings:\n  {LAX_OFF}: false\n  {LAX_ON}: true\n  server_name: seeded\n",
        encoding="utf-8",
    )
    try:
        asyncio.run(reset_runtime_settings())  # the seed only runs while the Setting table is empty
        result = asyncio.run(seed_config_from_yaml())
        assert result["settings"] == 3, result
        assert result["posture_skipped"] == 0 and result["posture_applied"] == 0
        assert get_settings().server_name == "seeded"
        assert get_settings().cookie_secure is False
    finally:
        if wrote:
            cfg_file.unlink(missing_ok=True)  # never leave a seed file for later startups
        _clean_settings()


def test_the_seed_refuses_a_laxing_row_it_cannot_assume_was_meant():
    """A seed file that would take a protection this box has turned **on** back off is still refused."""
    _clean_settings()
    asyncio.run(set_runtime_setting(LAX_OFF, True))
    try:
        result = import_result(model_sections=False)
        with capture_logs() as logs:
            asyncio.run(_apply_settings({LAX_OFF: False}, result))
        assert result["posture_skipped"] == 1
        assert get_settings().cookie_secure is True
        assert [e["event"] for e in logs if e["key"] == LAX_OFF] == ["config_posture_skipped"]
    finally:
        _clean_settings()


# --------------------------------------------------------------------------- the Settings page
def _page() -> str:
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        return c.get("/settings").text


def _posture_card(html: str) -> str:
    start = html.find("<h2>Security posture</h2>")
    assert start != -1, "the Security posture card is not on the page"
    end = html.find("</section>", start)
    return html[start:end]


def test_the_page_groups_the_three_keys_and_states_the_rule_once():
    """Grouping is the point: the rule is a property of the three keys together, not of each knob."""
    card = _posture_card(_page())
    for key in POSTURE_SETTINGS:
        assert f'name="{key}"' in card, key
    assert "?acknowledge_posture=true" in card
    assert "refused" in card.lower()
    # The rule is stated once on the card rather than three times inside three tooltips.
    assert card.count("acknowledge_posture") == 1
    # The keys left the cards that used to hold them, so a reader cannot find the SSRF toggle under
    # "deployment" and assume it is a deployment detail.
    deployment = _page()
    assert deployment.index("<h2>Security posture</h2>") < deployment.index(
        "<h2>Tunnel command &amp; deployment</h2>")
    assert settings_catalog.DEPLOYMENT_HELP and "allow_private_engine_urls" not in settings_catalog.DEPLOYMENT_HELP
    assert "allow_private_engine_urls" not in settings_catalog.ROUTING_HELP
    assert "cookie_secure" not in settings_catalog.ROUTING_HELP
    # The sign-in/sign-up guards keep their own card, and the posture keys are not in it. The card is
    # the guards' home, so #793's identify-door bound and #954's password re-verification bound sit
    # on it too — the cap's paragraph under the card says so, and the title stays the two guards it
    # was written for.
    guards = settings_catalog.ROUTING_GROUPS[-1]
    assert guards[1] == "Sign-in & sign-up guards"
    assert set(guards[3]) == {"login_fail_threshold", "login_fail_window_s", "login_backoff_max_s",
                              "login_ip_limit_per_min", "signup_ip_limit_per_min",
                              "signup_global_limit_per_min", "signup_backoff_max_s",
                              "key_identify_limit_per_min", "password_verify_limit_per_min"}


def test_a_key_running_without_its_protection_is_tagged_and_a_hardened_one_is_not():
    """The page must say which protections are currently off, not merely list the knobs.

    Signed in first: turning `cookie_secure` on makes later cookies `Secure`, and TestClient speaks
    plain HTTP, so the session cookie stops coming back and the next request in this client 403s.
    """
    _clean_settings()

    def field_block(card: str, key: str) -> str:
        """One posture field's markup: its label line up to its own control."""
        at = card.index(f'id="{key}"')
        return card[card.rindex('<div class="deployment-field">', 0, at):at]

    def chips(card: str) -> int:
        """How many keys carry the warning chip — not how often the prose names it."""
        return card.count("tag tag-danger")

    try:
        _ensure_admin()
        with TestClient(app) as c:
            _login(c)
            asyncio.run(set_runtime_setting(LAX_OFF, True))
            card = _posture_card(c.get("/settings").text)
            # `cookie_secure` is hardened now; the shipped default of the other two leaves exactly one
            # key open — private engine addresses — and that is the one carrying the chip.
            assert chips(card) == 1
            assert "protection off" not in field_block(card, LAX_OFF)
            assert "protection off" not in field_block(card, LAX_ON2)
            assert "protection off" in field_block(card, LAX_ON)
            assert "protected value" in card
            # The chip is named in the prose exactly once, whatever number of keys carry it.
            assert card.count("protection off") == chips(card) + 1
            asyncio.run(set_runtime_setting(LAX_OFF, False))
            assert chips(_posture_card(c.get("/settings").text)) == 2
    finally:
        _clean_settings()


def test_the_posture_keys_are_claimed_by_the_card_so_the_catch_all_stays_empty():
    """#236's contract: a key with no home falls through to "Other", which a default page must not show."""
    claimed = set(settings_catalog.SETTING_MEANINGS) | {
        k for _n, _t, _b, ks in settings_catalog.ROUTING_GROUPS for k in ks
    }
    assert [k for k in POSTURE_SETTINGS if k not in claimed] == []
    assert "<h2>Other</h2>" not in _page()


# --------------------------------------------------------------------------- the written guides
def test_the_admin_guide_documents_the_refusal_and_the_switch():
    """§6 is where an agent reads this before it trusts an import, so the flag has to be named there."""
    guide = (REPO / "docs" / "admin-api.md").read_text(encoding="utf-8")
    section = guide.split("## 6. Whole-config import / export")[1].split("## 7.")[0]
    assert "?acknowledge_posture=true" in section
    assert "posture_skipped" in section and "posture_applied" in section and "posture_changed" in section
    assert "config_posture_skipped" in section and "config_posture_changed" in section
    for key in POSTURE_SETTINGS:
        assert key in section, key


def test_the_hardening_checklist_says_a_document_cannot_decide_this_boxes_posture():
    """§12 is the checklist an operator follows to harden a box; the loophole has to be in it."""
    checklist = (REPO / "docs" / "security.md").read_text(encoding="utf-8")
    section = checklist.split("## 12. Hardening checklist")[1]
    assert "#279" in section
    assert "?acknowledge_posture=true" in section
    assert "config_posture_skipped" in section
