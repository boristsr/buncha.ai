"""#251: the Settings page's advanced tier — rarely-tuned knobs off the default page, not off the router.

The page showed every runtime setting with the same visual weight, so a tuning constant with a
researched default sat beside the knobs an operator tunes in their first week, and several of them
degrade routing silently if moved. Option 1 as decided on that ticket: one "Advanced" card at the
bottom, collapsed by default, holding those keys. Nothing is removed and nothing becomes env-only,
so the contracts that matter have to survive the move —

* every key is still editable through exactly one control, and still carries its tooltip naming key
  and env (#205: a hidden setting must still be *described*);
* a demoted key is still claimed by a routing group, so it cannot fall through to the "Other"
  fail-safe;
* the switches an operator may need on purpose stay on the default page — the warm guard's kill
  switch, the conversation instrument, the queue-admission knobs, retention policy;
* a group that moves wholesale keeps its blurb, because that prose is what explains its constants
  (the residency planner's "records and never acted on" is the clearest case);
* the Notifications card is split on the same rule as every other group (#251's answer to the one
  deviation from the ticket's list): its switches and its two provider fields stay on the card, its
  seven tuning numbers join the tier under a "Notifications" sub-heading, and the card's own nested
  collapse from #144 goes away because nothing is left inside it;
* the card is collapsed by default and remembers its state on the #144 localStorage contract, and
  saving a demoted key still takes effect exactly as before — presentation, not semantics.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models, settings_catalog
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.security import hash_password
from llm_router.settings_runtime import RUNTIME_SETTINGS, env_var_name, reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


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


def _page() -> str:
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        return c.get("/settings").text


def _rendered(text: str) -> str:
    """How Jinja's autoescape renders `text` in markup (& and ' are entity-escaped)."""
    return text.replace("&", "&amp;").replace("'", "&#39;")


def _subhead(title: str) -> str:
    """A group's heading once #251 has moved it inside the Advanced card."""
    return f'<h3 class="settings-subhead">{_rendered(title)}</h3>'


def _advanced(html: str) -> tuple[int, int]:
    """The Advanced card's span: from its `<h2>` to the fail-safe card that follows it, if any."""
    start = html.find("<h2>Advanced</h2>")
    assert start != -1, "the Advanced card is not on the page"
    tail = html.find("<h2>Other</h2>", start)
    return start, tail if tail != -1 else len(html)


# --------------------------------------------------------------------------- membership
def test_every_demoted_key_is_claimed_by_a_group():
    """A demoted key must live in a named group — a routing group or the Notifications card's own
    tier entry — so it renders in the Advanced card under a heading rather than in the ungrouped
    fail-safe, and a group can never lose its last key and vanish silently."""
    grouped = {k for _n, _t, _b, keys in settings_catalog.ROUTING_GROUPS for k in keys}
    grouped |= set(settings_catalog.NOTIFY_ADVANCED_GROUP[3])
    assert set(settings_catalog.ADVANCED_KEYS) <= grouped, "a demoted key belongs to no card"
    # The tier is a subset, not the whole surface: most keys stay on the default page. Written as a
    # doubling rather than `len(ADVANCED_KEYS) < len(RUNTIME_SETTINGS) // 2` because the floor division
    # makes an odd total one key stricter than the rule states — 56 demoted of 113 is a minority
    # (49.6 %), yet `56 < 113 // 2` is false. #475's `warm_wait_shadow_enabled` is what made the two
    # readings disagree: adding one demoted knob to an odd registry tripped a boundary the assertion was
    # never meant to draw.
    assert 2 * len(settings_catalog.ADVANCED_KEYS) < len(RUNTIME_SETTINGS)


def test_the_switches_an_operator_may_need_stay_on_the_default_page():
    """Least privilege is about the tuning constants, not about hiding the off switches.

    Each of these is something an operator turns on or off deliberately: the warm guard's kill
    switch (#103), the conversation instrument (#165), the admission knobs that answer "my users
    are getting 503s" (#82), the retention policy, the log level, the body-size limits — general and
    keyless (#208) — the SSRF guard and the signup gates. None of them may end up behind the Advanced toggle.
    """
    stays = {
        "warm_guard_enabled", "conv_telemetry_enabled", "pin_ttl_s",
        "queue_global_depth", "queue_per_key_depth", "queue_wait_timeout_s",
        "rate_limit_per_key_per_min", "cancel_queued_on_disconnect",
        "health_check_interval_s", "health_failure_threshold", "request_log_retention_days",
        "log_level", "max_request_body_bytes", "anonymous_max_request_body_bytes",
        "response_state_ttl_s",
        # #355's chain re-home: the one routing rule on the pin-displacement card that moves traffic, so
        # its off switch is findable without opening anything. Its three shadows beside it stay demoted —
        # they record a counterfactual and act on nothing.
        "chain_rehome_enabled",
        "allow_private_engine_urls", "allow_public_signup",
    }
    assert stays & set(settings_catalog.ADVANCED_KEYS) == set()
    # The Notifications card follows the same rule as every other group (#251's answer): its
    # switches and its two "who gets told" fields stay on the card, its numbers join the tier.
    card_knobs = set(settings_catalog.NOTIFY_TOGGLES) | set(settings_catalog.NOTIFY_SETUP)
    assert card_knobs & set(settings_catalog.ADVANCED_KEYS) == set()
    assert set(settings_catalog.NOTIFY_TUNING) <= set(settings_catalog.ADVANCED_KEYS)


# --------------------------------------------------------------------------- rendering
def test_the_advanced_card_is_last_and_collapsed_by_default():
    html = _page()
    start, _end = _advanced(html)
    # After every default card, before the fail-safe: the page reads top-down by how often you touch it.
    last_default_group = max(
        html.find(f"<h2>{t.replace('&', '&amp;')}</h2>")
        for _n, t, _b, ks in settings_catalog.ROUTING_GROUPS
        if any(k not in settings_catalog.ADVANCED_KEYS for k in ks)
    )
    assert last_default_group != -1 and last_default_group < start

    block = html[start:]
    assert 'class="settings-subsection"' in block
    assert 'data-section="settings-advanced"' in block, "state is not remembered on the #144 contract"
    assert "<details class=\"settings-subsection\" data-section=\"settings-advanced\">" in block
    assert "<details open" not in block, "the card must start collapsed"
    assert "Show advanced settings" in block
    # The intro says what the tier is, so expanding it explains what the reader is about to touch.
    # Flattened because the paragraph is wrapped across source lines.
    flat = " ".join(block.split())
    assert "Tuning constants with researched defaults" in flat
    assert "not to improve the router generally" in flat
    assert "env-only" in flat, "the card should say nothing here is env-only"


def test_demoted_keys_render_once_inside_the_card_with_their_tooltips():
    """#205's contract holds inside a collapsed card: described, not merely present."""
    html = _page()
    start, end = _advanced(html)
    for key in settings_catalog.ADVANCED_KEYS:
        assert html.count(f'name="{key}"') == 1, f"{key} rendered twice or not at all"
        assert start < html.index(f'name="{key}"') < end, f"{key} is outside the Advanced card"
        assert f'data-id="{key} · {env_var_name(key)}"' in html, f"{key} lost its tooltip"
        assert f'aria-label="More about {settings_catalog.SETTING_LABELS[key]} ({key})"' in html


def test_no_default_card_holds_a_demoted_key():
    """The default page contains no demoted control, so "collapsed" is the whole story."""
    html = _page()
    start, _end = _advanced(html)
    before = html[:start]
    for key in settings_catalog.ADVANCED_KEYS:
        assert f'name="{key}"' not in before, f"{key} is still on the default page"


def test_a_group_that_moves_wholesale_keeps_its_explanation():
    """The residency planner and the score weights leave the default page entirely, and their cards'
    blurbs travel with them — the sentence that says the planner records and never acts is the only
    thing that explains those six numbers."""
    html = _page()
    _start, end = _advanced(html)
    for title, phrase in (
        ("Conversation residency", "never acted on"),
        ("Routing score weights", "ignores these weights"),
    ):
        heading = _subhead(title)
        assert heading in html, f"{title} did not move into the Advanced card"
        anchor = html.index(heading)
        assert anchor < end
        assert _rendered(phrase) in html[anchor:anchor + 700], f"{title} lost its blurb"


def test_a_partially_demoted_group_keeps_its_card_and_splits_its_keys():
    """The warm guard keeps a card on the default page for its kill switch, and its eight timeouts
    appear under the same title inside the Advanced card."""
    html = _page()
    start, _end = _advanced(html)
    assert "<h2>Warm-handoff guard</h2>" in html[:start]
    assert 'name="warm_guard_enabled"' in html[:start]
    assert _subhead("Warm-handoff guard") in html[start:]
    for key in ("warm_valid_s", "warm_probe_timeout_s", "warm_instant_failure_ms"):
        assert start < html.index(f'name="{key}"')


def test_the_control_that_moves_a_chain_stays_on_the_page_beside_the_shadows_that_only_read():
    """#355's re-home splits the pin-displacement card, and the split is the routing decision written
    as markup.

    The three instruments on that card answer "could this have gone elsewhere, and what would it have
    cost" and change nothing, so they live in the collapsed card with the other researched constants.
    Chain re-home is the fourth key on the same card, and it *does* change routing: a chain whose holder
    cannot serve it now continues on another machine. So its off switch sits on the default page — an
    operator who decides their chains must not move needs to find it in the same place they find the
    warm guard's, not one expansion deep in a card whose heading says "shadow".
    """
    html = _page()
    start, _end = _advanced(html)
    assert "<h2>Pin displacement shadow</h2>" in html[:start]
    assert 'name="chain_rehome_enabled"' in html[:start]
    assert _subhead("Pin displacement shadow") in html[start:]
    for key in ("pin_flip_shadow_enabled", "pin_flip_cooldown_s", "chain_shadow_enabled"):
        assert start < html.index(f'name="{key}"'), f"{key} left the tier it belongs in"


# --------------------------------------------------------------------------- the notification split (#251's answer)
def test_the_notification_numbers_join_the_tier_and_the_card_keeps_switches_and_fields():
    """The maintainer's answer to the one deviation from the ticket's list (#251, comment 6685).

    Notifications had exactly the same shape as every other group — two kill switches and seven
    numbers — so keeping the numbers on the card made the tier follow two rules instead of one and
    left Notifications the densest card on the default page. The numbers now move under their own
    sub-heading inside the collapsed card, attributable to notifications rather than floating among
    unrelated constants, while the switches and the two provider fields stay beside the toggles.
    """
    html = _page()
    start, _end = _advanced(html)
    heading = _subhead("Notifications")
    assert heading in html[start:], "the numbers moved without a heading of their own"
    anchor = html.index(heading)
    assert _rendered("How often the notification bus runs") in html[anchor:anchor + 700], \
        "the sub-section lost the sentence that says what these numbers tune"
    for key in settings_catalog.NOTIFY_TUNING:
        assert html.count(f'name="{key}"') == 1, f"{key} rendered twice or not at all"
        assert anchor < html.index(f'name="{key}"') < _end, f"{key} is not under its sub-heading"

    # The card is where a reader decides what to hear at all: switches, then who gets told.
    card_at = html.find("<h2>Notifications</h2>")
    assert card_at != -1 and card_at < start
    for key in tuple(settings_catalog.NOTIFY_TOGGLES) + settings_catalog.NOTIFY_SETUP:
        assert html.find(f'name="{key}"') < start, f"{key} left the Notifications card"
    # The card's own nested collapse (#144) is empty now, so it is gone rather than an empty shell.
    assert 'data-section="notifications-advanced"' not in html
    # The summary line names the groups, so the reader knows what is in the card before opening it.
    summary = html[html.index("Show advanced settings"):html.index("Show advanced settings") + 500]
    assert "Notifications" in summary


# --------------------------------------------------------------------------- semantics unchanged
def test_a_demoted_key_still_edits_at_runtime_from_the_same_form():
    """Presentation only: the fields live in the same form, so a collapsed card changes nothing about
    how a value is saved or applied — an operator who opens it can still change it live, and a
    browser that leaves it closed still posts the field (a closed `<details>` keeps its inputs)."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            page = c.get("/settings").text
            start, _end = _advanced(page)
            assert 'name="warm_valid_s"' in page[start:]

            saved = c.post(
                "/settings",
                data={"csrf_token": c.cookies.get("lr_csrf"), "warm_valid_s": "77"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            assert get_settings().warm_valid_s == 77
            assert c.get("/admin/api/v1/settings").json()["overrides"]["warm_valid_s"] == 77
            # It is still in the runtime-editable shape an agent reads, tier or no tier.
            assert "warm_valid_s" in c.get("/admin/api/v1/settings").json()["effective"]
    finally:
        asyncio.run(reset_runtime_settings())
