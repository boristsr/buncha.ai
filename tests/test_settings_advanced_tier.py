"""#251 + #1124: the Settings page's advanced tier — per card, not page-level.

#251 moved rarely-tuned knobs off the default page and into one "Advanced" card at the bottom.
#1124 reshaped the tier: each group card carries its own collapsed Advanced section, so a tuning
constant sits under the heading that owns it instead of a sixth card a reader has to hunt through,
and three keys came back to the top of their card because a rule that can make a caller wait is
one an operator has to be able to see (#1124's residency trio: the global switch, the window, the
minimum replies). Nothing is removed and nothing becomes env-only, so the contracts that matter
have to survive the reshaping —

* every key is still editable through exactly one control, and still carries its tooltip naming
  key and env (#205: a hidden setting must still be *described*);
* a demoted key is still claimed by a routing group (or the Notifications card's own tier entry),
  so it cannot fall through to the "Other" fail-safe;
* the switches an operator may need on purpose stay at the top of their card — the guard's kill
  switch, the conversation instrument, the queue-admission knobs, retention policy, and #1124's
  three residency controls;
* a group that moves wholesale still renders its heading and blurb at the card level, because that
  prose is what explains its constants (the score weights are the only group left that moves whole);
* the Notifications card is split on the same rule as every other group (#251's answer to the one
  deviation): its switches and its provider fields stay on the card, its seven tuning numbers sit
  in the card's own collapse (#1124, restoring #144's nested shape);
* each section is collapsed by default and remembers its state on the #144 localStorage contract,
  and saving a demoted key still takes effect exactly as before — presentation, not semantics.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models, settings_catalog
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS, env_var_name, reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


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


def _group_of(key: str) -> str:
    """The section id a demoted key belongs in: its routing group, or the Notifications card."""
    for name, _title, _blurb, keys in settings_catalog.ROUTING_GROUPS:
        if key in keys:
            return name
    assert key in settings_catalog.NOTIFY_ADVANCED_GROUP[3], f"{key} is demoted but claimed nowhere"
    return "notifications"


def _advanced_span(html: str, group: str) -> tuple[int, int]:
    """One card's collapsed Advanced section, from its `<details>` open tag to its close."""
    start = html.find(f'data-section="settings-advanced-{group}"')
    assert start != -1, f"the {group} card carries no Advanced section"
    end = html.find("</details>", start)
    assert end != -1, f"the {group} card's Advanced section is not closed"
    return start, end


# --------------------------------------------------------------------------- membership
def test_every_demoted_key_is_claimed_by_a_group():
    """A demoted key must live in a named group — a routing group or the Notifications card's own
    tier entry — so it renders in that card's Advanced section rather than in the ungrouped
    fail-safe, and a group can never lose its last key and vanish silently."""
    grouped = {k for _n, _t, _b, keys in settings_catalog.ROUTING_GROUPS for k in keys}
    grouped |= set(settings_catalog.NOTIFY_ADVANCED_GROUP[3])
    assert set(settings_catalog.ADVANCED_KEYS) <= grouped, "a demoted key belongs to no card"
    # The tier is a subset, not the whole surface: most keys stay at the top of their card. Written
    # as a doubling rather than `len(ADVANCED_KEYS) < len(RUNTIME_SETTINGS) // 2` because the floor
    # division makes an odd total one key stricter than the rule states — an odd registry would
    # trip a boundary the assertion was never meant to draw (#475 measured exactly that).
    assert 2 * len(settings_catalog.ADVANCED_KEYS) < len(RUNTIME_SETTINGS)


def test_the_switches_an_operator_may_need_stay_on_the_default_page():
    """Least privilege is about the tuning constants, not about hiding the off switches.

    Each of these is something an operator turns on or off deliberately: the guard's kill switch
    (#103), the conversation instrument (#165), the admission knobs that answer "my users are
    getting 503s" (#82), the retention policy, the log level, the body-size limits — general and
    keyless (#208) — the SSRF guard and the signup gates, and #1124's residency trio, because a
    rule that can make a caller wait is one an operator has to be able to see. None of them may
    end up behind an Advanced toggle.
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
        # #1124: the residency card's three acting controls — the global switch (#439), the window
        # and the minimum replies (#664's pair) — came back to the top of the card. What demotes is
        # the measurement and the bounds it is priced in.
        "conv_residency_enabled", "conv_residency_window_s", "conv_residency_min_replies",
        "allow_private_engine_urls", "allow_public_signup",
    }
    assert stays & set(settings_catalog.ADVANCED_KEYS) == set()
    # The Notifications card follows the same rule as every other group (#251's answer): its
    # switches and its "who gets told" fields stay on the card, its numbers join the tier.
    card_knobs = set(settings_catalog.NOTIFY_TOGGLES) | set(settings_catalog.NOTIFY_SETUP)
    assert card_knobs & set(settings_catalog.ADVANCED_KEYS) == set()
    assert set(settings_catalog.NOTIFY_TUNING) <= set(settings_catalog.ADVANCED_KEYS)


# --------------------------------------------------------------------------- rendering
def test_the_tier_is_per_card_and_no_page_level_card_remains():
    """#1124's shape: every group with a demoted key carries its own collapsed section, the page
    has no bottom "Advanced" card to hunt through, and every section starts collapsed."""
    html = _page()
    assert "<h2>Advanced</h2>" not in html, "the page-level Advanced card came back"
    assert "<details open" not in html, "an Advanced section must start collapsed"
    for _name, title, _blurb, keys in settings_catalog.ROUTING_GROUPS:
        demoted = [k for k in keys if k in settings_catalog.ADVANCED_KEYS]
        if not demoted:
            assert f'data-section="settings-advanced-{_name}"' not in html, \
                f"{title} renders an empty Advanced section"
            continue
        start, end = _advanced_span(html, _name)
        block = html[start:end]
        assert "Show advanced settings" in block
        assert f"({len(demoted)}" in block, f"{title}: the summary does not count its constants"
        # The section sits inside its own card: after the card's heading.
        card = html.find(f"<h2>{_rendered(title)}</h2>")
        assert card != -1 and card < start, f"{title}: the section is not inside its card"
    # The Notifications card carries one too, on the same contract, and it sits above the routing
    # cards — the card it belongs to is the first card an operator meets below the dedicated ones.
    n_start, n_end = _advanced_span(html, "notifications")
    notify = html.find("<h2>Notifications</h2>")
    first_routing = min(html.find(f"<h2>{_rendered(t)}</h2>")
                        for _n, t, _b, _k in settings_catalog.ROUTING_GROUPS)
    assert notify < n_start < n_end < first_routing, "the Notifications section is not on its card"


def test_demoted_keys_render_once_inside_their_card_with_their_tooltips():
    """#205's contract holds inside a collapsed section: described, not merely present."""
    html = _page()
    for key in settings_catalog.ADVANCED_KEYS:
        assert html.count(f'name="{key}"') == 1, f"{key} rendered twice or not at all"
        start, end = _advanced_span(html, _group_of(key))
        assert start < html.index(f'name="{key}"') < end, f"{key} is outside its card's Advanced"
        assert f'data-id="{key} · {env_var_name(key)}"' in html, f"{key} lost its tooltip"
        assert f'aria-label="More about {settings_catalog.SETTING_LABELS[key]} ({key})"' in html


def test_no_demoted_control_renders_at_the_top_of_its_card():
    """The part of a card above its collapse holds only keys that stayed: "collapsed" is the whole
    story for every demoted key."""
    html = _page()
    for _name, title, _blurb, keys in settings_catalog.ROUTING_GROUPS:
        demoted = [k for k in keys if k in settings_catalog.ADVANCED_KEYS]
        if not demoted:
            continue
        card = html.find(f"<h2>{_rendered(title)}</h2>")
        start, _end = _advanced_span(html, _name)
        top = html[card:start]
        for key in demoted:
            assert f'name="{key}"' not in top, f"{key} is still at the top of the {title} card"


def test_a_group_that_moves_wholesale_keeps_its_explanation():
    """The score weights are the one group whose every key is demoted (#1124 left the residency
    card's acting controls at the top, so scoring is the last wholesale card). Its heading and
    blurb stay at the card level — the sentence that says virtual models ignore these weights is
    the only thing that explains the six numbers inside the collapse."""
    html = _page()
    card = html.find("<h2>Routing score weights</h2>")
    assert card != -1, "the wholesale group lost its heading"
    start, end = _advanced_span(html, "scoring")
    assert card < start, "the wholesale group's collapse came before its heading"
    assert _rendered("ignores these weights") in html[card:start], "the blurb left the card level"
    for key in ("score_w_tps", "score_w_lat", "node_fast_tps_threshold"):
        assert start < html.index(f'name="{key}"') < end, f"{key} left the wholesale card"


def test_a_partially_demoted_group_keeps_its_card_and_splits_its_keys():
    """The guard keeps a card at the top of the page for its kill switch, and its timings appear
    inside the same card's collapse."""
    html = _page()
    card = html.find("<h2>Model Thrash Prevention</h2>")
    assert card != -1
    start, _end = _advanced_span(html, "warm")
    assert 'name="warm_guard_enabled"' in html[card:start]
    for key in ("warm_valid_s", "warm_probe_timeout_s", "warm_instant_failure_ms",
                "model_lease_s", "model_lease_idle_release_s"):
        assert start < html.index(f'name="{key}"'), f"{key} left the tier it belongs in"


def test_the_control_that_moves_a_chain_stays_on_the_page_beside_the_shadows_that_only_read():
    """#355's re-home splits the pin-displacement card, and the split is the routing decision written
    as markup.

    The three instruments on that card answer "could this have gone elsewhere, and what would it have
    cost" and change nothing, so they live in the collapse with the other researched constants.
    Chain re-home is the fourth key on the same card, and it *does* change routing: a chain whose holder
    cannot serve it now continues on another machine. So its off switch sits at the top of the card —
    an operator who decides their chains must not move needs to find it in the same place they find
    the guard's kill switch, not one expansion deep in a card whose heading says "shadow".
    """
    html = _page()
    card = html.find("<h2>Pin displacement shadow</h2>")
    assert card != -1
    start, _end = _advanced_span(html, "pinflip")
    assert 'name="chain_rehome_enabled"' in html[card:start]
    for key in ("pin_flip_shadow_enabled", "pin_flip_cooldown_s", "chain_shadow_enabled"):
        assert start < html.index(f'name="{key}"'), f"{key} left the tier it belongs in"


def test_the_residency_card_keeps_its_three_acting_controls_at_the_top():
    """#1124's residency model, as markup: the card is named for the benefit it prevents, the three
    controls that can make a caller wait sit at the top, and everything that only measures or
    prices lives inside the card's collapse."""
    html = _page()
    card = html.find("<h2>Prefill Thrash Prevention</h2>")
    assert card != -1, "the residency card lost its renamed heading"
    start, _end = _advanced_span(html, "residency")
    top = html[card:start]
    assert _rendered("Prefill thrash prevention") in top, "the blurb is not benefit-led"
    for key in ("conv_residency_enabled", "conv_residency_window_s", "conv_residency_min_replies"):
        assert f'name="{key}"' in top, f"{key} did not come back to the top of the card"
    for key in ("conv_shadow_enabled", "conv_residency_floor_chars", "conv_prefill_ms_per_kchar"):
        assert start < html.index(f'name="{key}"'), f"{key} left the residency tier"


# --------------------------------------------------------------------------- the notification split
def test_the_notification_numbers_sit_in_the_card_s_own_collapse():
    """#251's split, reshaped by #1124: the numbers left the card for a page-level tier and came
    back to a collapse of their own on the card they belong to. The switches and the provider
    fields stay beside the toggles, and the explanation of the numbers travels with them."""
    html = _page()
    card = html.find("<h2>Notifications</h2>")
    assert card != -1
    start, end = _advanced_span(html, "notifications")
    assert card < start, "the collapse came before the card's heading"
    assert _rendered("How often the notification bus runs") in html[start:end], \
        "the section lost the sentence that says what these numbers tune"
    for key in settings_catalog.NOTIFY_TUNING:
        assert html.count(f'name="{key}"') == 1, f"{key} rendered twice or not at all"
        assert start < html.index(f'name="{key}"') < end, f"{key} is not inside the card's collapse"
    # The card is where a reader decides what to hear at all: switches, then who gets told, then
    # the tuning — all above the routing cards.
    for key in tuple(settings_catalog.NOTIFY_TOGGLES) + settings_catalog.NOTIFY_SETUP:
        pos = html.find(f'name="{key}"')
        assert card < pos < start, f"{key} left the part of the card an operator reads first"


# --------------------------------------------------------------------------- the renames (#1124)
def test_the_renamed_controls_are_the_page_s_words():
    """#1124's three plain-English renames, and the retention card's privacy sentence.

    The old names described the mechanism ("telemetry", "handoff", "residency"); the new ones say
    what the operator gets — knowing which conversation a request continues, not swapping models
    more than the work serves, and not rebuilding a prefix that is already warm. The retention
    blurb has to say the request log holds metadata, never contents, because that is the fact a
    reader deciding how long to keep rows is entitled to before they choose a window.
    """
    html = _page()
    for words in ("Conversation Continuation Identification", "Model Thrash Prevention",
                  "Prefill Thrash Prevention"):
        assert words in html, f"the rename to {words!r} is not on the page"
    # The old names are gone as *controls* — the aria-label a screen reader reads is the label, so
    # its absence says the control was renamed, not merely re-described. The mechanism words keep
    # their places where they describe what a knob does ("Conversation telemetry: roughly how many
    # message characters…" still names the instrument inside its two sub-keys' help).
    assert "More about Conversation telemetry (conv_telemetry_enabled)" not in html
    assert "More about Warm-handoff guard (warm_guard_enabled)" not in html
    assert "Warm-handoff guard" not in html
    flat = " ".join(html.split())
    assert "never its contents" in flat, "the retention card does not say rows hold no contents"
    assert "no retention window can expose it" in flat


# --------------------------------------------------------------------------- semantics unchanged
def test_a_demoted_key_still_edits_at_runtime_from_the_same_form():
    """Presentation only: the fields live in the same form, so a collapsed section changes nothing
    about how a value is saved or applied — an operator who opens it can still change it live, and
    a browser that leaves it closed still posts the field (a closed `<details>` keeps its inputs)."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            page = c.get("/settings").text
            start, end = _advanced_span(page, "warm")
            assert 'name="warm_valid_s"' in page[start:end]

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