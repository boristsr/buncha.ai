"""#205: the Settings page names each setting and exposes its key + env variable.

Every runtime key gets a display name (`settings_catalog.SETTING_LABELS`), a "?" tooltip whose
first line is `<key> · LLM_ROUTER_<KEY>`, and a home in a named group instead of one run-on
"Routing & system" table. These tests pin the registry↔page contract: one badge per registered
key, each key reachable through exactly one control, the display name where the key used to be,
and the fail-safe card that keeps an ungrouped key editable. #251 adds the advanced tier: some keys
move into one collapsed card at the bottom, so a group's heading may be an `<h3>` inside that card,
which changes where a control is found but never whether it exists. #303 moved the labels and the
grouping dictionaries out of `admin/web.py` into `settings_catalog`, the one catalogue both this
page and the settings reference read; the assertions below are unchanged apart from where the
structures now come from. #371 moved the Vulnerability disclosure card to the bottom of the page,
immediately above the Advanced tier, and one assertion below pins that position so the card cannot
creep back to the fourth slot #281 gave it.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models, settings_catalog
from llm_router.config import ENV_PREFIX, Settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.security import hash_password
from llm_router.settings_catalog import SETTING_LABELS
from llm_router.settings_runtime import RUNTIME_SETTINGS, env_var_name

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


def _heading(title: str) -> str:
    return f"<h2>{_rendered(title)}</h2>"


def _subhead(title: str) -> str:
    """A group's heading once #251 has moved it inside the Advanced card."""
    return f'<h3 class="settings-subhead">{_rendered(title)}</h3>'


def _group_anchor(html: str, title: str) -> int:
    """Where a group's title renders.

    #251: a group with any setting left on the default page keeps its `<h2>` card; a group whose
    every setting is demoted moves wholesale into the Advanced card and renders as an `<h3>` inside
    it. A group that splits renders both — its card first, its sub-section later — so the card
    heading is the anchor whenever it exists.
    """
    card = html.find(_heading(title))
    return card if card != -1 else html.find(_subhead(title))


def _advanced_span(html: str) -> tuple[int, int]:
    """The page-level Advanced card's span, from its `<h2>` to the fail-safe card after it."""
    start = html.find("<h2>Advanced</h2>")
    assert start != -1, "the Advanced card is not on the page"
    tail = html.find("<h2>Other</h2>", start)
    return start, tail if tail != -1 else len(html)


def _routing_cards_span(html: str) -> tuple[int, int]:
    """The routing group cards only: from the first group heading up to the Advanced card.

    #251 put demoted keys — including the notification tuning numbers — inside that last card, so
    "no notify knob inside a routing card" is measured against the cards, not the page's tail.
    """
    start = min(
        pos
        for _n, t, _b, _k in settings_catalog.ROUTING_GROUPS
        for pos in (
            html.find(f"<h2>{t.replace('&', '&amp;')}</h2>"),
            html.find(f'<h3 class="settings-subhead">{t.replace("&", "&amp;")}</h3>'),
        )
        if pos != -1
    )
    advanced = html.find("<h2>Advanced</h2>")
    return start, advanced if advanced != -1 else len(html)


# --------------------------------------------------------------------------- registry contract
def test_every_runtime_key_has_a_display_name():
    """The label table and the runtime registry must cover the same keys, so a new knob cannot
    reach the page as an unlabelled snake_case identifier."""
    assert set(SETTING_LABELS) == set(RUNTIME_SETTINGS)
    for key, label in SETTING_LABELS.items():
        assert label != key, key          # prose, not the identifier it replaces
        assert "_" not in label, key      # no snake_case leaking into a heading
        assert label[0].isupper(), key


def test_env_var_name_is_the_variable_pydantic_actually_reads():
    assert env_var_name("queue_global_depth") == "LLM_ROUTER_QUEUE_GLOBAL_DEPTH"
    assert env_var_name("server_name") == ENV_PREFIX + "SERVER_NAME"
    # Derived from Settings' own prefix: the page can never advertise a name that is never read.
    assert Settings.model_config["env_prefix"] == ENV_PREFIX


# --------------------------------------------------------------------------- page rendering
def test_page_renders_display_names_instead_of_raw_keys():
    html = _page()
    for label in (
        "Server name", "Agent container name", "Public URL", "Allow private engine URLs",
        "Allow public signup", "Auto-approve signups", "Global queue depth",
        # SPEC-R1 retired "Per-server queue factor" (#393 comment 14939), so this list carries the two
        # queue controls that exist now: the one line every server shares, and the per-key bound on how
        # much of it one credential may occupy (#342).
        "Per-key queue depth",
        "Cold prefill cost", "Fast-node throughput threshold", "Gotify priority",
        "Conversation pin TTL", "Secure cookies",
    ):
        assert label in html
    # The key used to be the visible label, as <code> in both tables and <strong> in the cards.
    for key in RUNTIME_SETTINGS:
        assert f"<code>{key}</code>" not in html
        assert f"<strong>{key}</strong>" not in html


def test_every_setting_has_a_tooltip_naming_key_and_env():
    html = _page()
    # One badge per registered key — the 8 that had none before (branding, deployment, signup,
    # the allow list) included.
    assert html.count('class="tip"') == len(RUNTIME_SETTINGS)
    for key in RUNTIME_SETTINGS:
        assert f'data-id="{key} · {env_var_name(key)}"' in html, key
    # Screen readers got the key only (#76); the aria-label now names the setting too.
    assert 'aria-label="More about Per-key queue depth (queue_per_key_depth)"' in html
    assert 'aria-label="More about Server name (server_name)"' in html
    # The no-JS path keeps the same identifier inside the native title attribute.
    assert (
        'title="queue_global_depth · LLM_ROUTER_QUEUE_GLOBAL_DEPTH — Maximum requests the router '
        'holds'
    ) in html
    # A key with no prose still gets its identifier in the title (nothing renders an empty badge).
    assert 'data-id="ip_allowlist · LLM_ROUTER_IP_ALLOWLIST"' in html


# --------------------------------------------------------------------------- grouping
def test_routing_settings_are_grouped_under_named_cards():
    """#205's card contract, as split by #251: each group has a heading, a blurb, and every one of
    its keys after that heading — on its own card when any key stays on the default page, or as a
    sub-section of the Advanced card when the whole group has been demoted."""
    html = _page()
    # Each group's blurb and table are bounded by the *next* heading rather than by a byte window
    # measured from this one: a group's prose grows with what the group needs explaining (#439's
    # residency blurb now says which two switches must both be on before any hold acts), and the
    # contract here is that the blurb and the keys belong to this heading, not that they are close
    # to it.
    headings = ("<h2>", '<h3 class="settings-subhead">')
    for _name, title, blurb, keys in settings_catalog.ROUTING_GROUPS:
        anchor = _group_anchor(html, title)
        assert anchor != -1, title
        end = min(
            (i for i in (html.find(tag, anchor + 1) for tag in headings) if i != -1),
            default=len(html),
        )
        section = html[anchor:end]
        assert _rendered(blurb) in section, f"{title}: blurb not under its heading"
        # Every key of the group is editable below its heading, in one wrapped table (#68).
        positions = [html.find(f'name="{k}"', anchor) for k in keys]
        assert all(p > anchor for p in positions), title
        assert 'class="table-scroll"' in section, title
    assert _heading("Routing & system") not in html


def test_the_logging_card_describes_both_knobs_and_other_stays_empty():
    """#236's contract survives #251: `slow_response_log_ms` has prose and a real home, so the
    catch-all "Other" card has no member and must not render. Where it sits changed — the key is
    now demoted into the Advanced card (its placement there is `test_settings_advanced_tier.py`) —
    but "described, not merely present" and "Other is empty" are what #236 actually pinned."""
    html = _page()
    logging_at = html.find(_heading("Logging"))
    assert logging_at != -1
    assert 'name="log_level"' in html[logging_at:]

    # The badge carries prose, not just the identifier (#205's contract: prose + key + env name).
    # Jinja escapes the apostrophe in the tooltip attribute, hence `_rendered`.
    assert _rendered(
        "Log a warning when a response's first byte takes at least this many milliseconds."
    ) in html
    assert "0 turns the guard off" in html

    assert "<h2>Other</h2>" not in html, "a default instance should leave the catch-all card empty"


def test_no_runtime_key_is_left_unclaimed_by_the_cards():
    """Every runtime key is either in a routing group or owned by a dedicated card (notifications,
    the allow list, deployment, account signup). A key in neither place still renders, but only as
    a fail-safe — this is the assertion that caught #236's gap."""
    claimed = set(settings_catalog.SETTING_MEANINGS) | {
        k for _n, _t, _b, ks in settings_catalog.ROUTING_GROUPS for k in ks
    }
    assert [k for k in RUNTIME_SETTINGS if k not in claimed] == []


def test_every_runtime_key_is_reachable_through_exactly_one_control():
    """No key may be dropped by the grouping, nor rendered twice (a duplicate would post twice).

    The four notification toggles are the only keys with two inputs, because each checkbox is
    preceded by its hidden "false" sentinel (#144).
    """
    html = _page()
    toggles = set(settings_catalog.NOTIFY_TOGGLES)
    for key in RUNTIME_SETTINGS:
        expected = 2 if key in toggles else 1
        assert html.count(f'name="{key}"') == expected, key


def test_notification_keys_do_not_leak_into_the_routing_groups():
    """#144 owns the Notifications card; the routing group cards must not duplicate its knobs.

    #251 moved the notification tuning numbers into the page-level Advanced card, which sits after
    the routing cards, so the contract to hold is that no notify_* control appears *inside a routing
    card* and that each key renders once — not that the whole page after the first card is clean.
    """
    html = _page()
    cards_start, cards_end = _routing_cards_span(html)
    assert cards_start != -1
    advanced_start, _advanced_end = _advanced_span(html)
    toggles = set(settings_catalog.NOTIFY_TOGGLES)
    for key in settings_catalog.NOTIFY_KEYS:
        occurrences = [i for i in range(len(html)) if html.startswith(f'name="{key}"', i)]
        assert len(occurrences) == (2 if key in toggles else 1), key
        assert all(not cards_start <= i < cards_end for i in occurrences), \
            f"{key} appears inside a routing group card"
    # The two halves of the card's split: setup above every routing card, tuning below it.
    for key in settings_catalog.NOTIFY_SETUP:
        assert html.find(f'name="{key}"') < cards_start, key
    for key in settings_catalog.NOTIFY_TUNING:
        assert html.find(f'name="{key}"') > advanced_start, key


def test_an_unclaimed_key_still_renders_in_other(monkeypatch):
    """The fail-safe card: a registry key no group claims must stay editable, not vanish."""
    groups = [g for g in settings_catalog.ROUTING_GROUPS if g[0] != "scoring"]
    monkeypatch.setattr(settings_catalog, "ROUTING_GROUPS", tuple(groups))
    html = _page()
    assert "<h2>Other</h2>" in html
    assert 'name="score_w_tps"' in html
    assert "Score weight — throughput" in html


def test_the_disclosure_card_sits_below_the_cards_an_operator_tunes():
    """#371: the vulnerability-disclosure card is set-and-forget, so it belongs at the bottom.

    #281 put it fourth, directly after Branding, on the reasoning that a security artefact should be
    easy to find. In practice it is filled once and only revisited to retire the contact, so an
    operator scanning the page for *Branding* ran into a public disclosure field instead — and #251's
    own rule for the bottom of the page is "the rarely-touched thing goes below the tuned ones".

    Position is all this pins. The card's prose and its single control are #281's contract
    (`test_security_txt.py`) and #205's registry contract above, both indifferent to where it sits;
    without this assertion the card can creep back to position 4 in a later refactor.
    """
    html = _page()
    disclosure = html.find(_heading("Vulnerability disclosure"))
    assert disclosure != -1, "the disclosure card is not on the page"

    # Directly above the Advanced tier: nothing else follows it but the fail-safe card.
    advanced, _end = _advanced_span(html)
    assert disclosure < advanced, "the disclosure card has moved inside or below the Advanced tier"

    # Above it: every routing group card that still renders on the default page (Data retention,
    # Sign-in & sign-up guards are the last two), and the dedicated cards an operator tunes. A group
    # demoted wholesale into the tier has no `<h2>` of its own, so it is skipped rather than asserted.
    for _n, title, _b, _k in settings_catalog.ROUTING_GROUPS:
        anchor = html.find(_heading(title))
        if anchor != -1:
            assert anchor < disclosure, f"{title} now sits below the disclosure card"
    for title in ("Client IP allow list", "Security posture", "Branding", "Notifications"):
        assert html.find(_heading(title)) < disclosure, title

    # Its one control is still reachable exactly once, from the card at its new position.
    positions = [i for i in range(len(html)) if html.startswith('name="security_contact"', i)]
    assert len(positions) == 1, "the disclosure field is rendered more than once"
    assert positions[0] > disclosure


def test_ip_allowlist_textarea_has_a_label_and_a_badge():
    """The allow list had a paragraph and a bare textarea: no accessible name, no key/env."""
    html = _page()
    assert '<label for="ip_allowlist"><strong>Allowed client addresses</strong></label>' in html
    assert 'data-id="ip_allowlist · LLM_ROUTER_IP_ALLOWLIST"' in html
