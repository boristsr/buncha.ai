"""#205: the Settings page names each setting and exposes its key + env variable.

Every runtime key gets a display name (`settings_runtime.SETTING_LABELS`), a "?" tooltip whose
first line is `<key> · LLM_ROUTER_<KEY>`, and a home in a named group instead of one run-on
"Routing & system" table. These tests pin the registry↔page contract: one badge per registered
key, each key reachable through exactly one control, the display name where the key used to be,
and the fail-safe card that keeps an ungrouped key editable.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.admin import web as web_module
from llm_router.config import ENV_PREFIX, Settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.security import hash_password
from llm_router.settings_runtime import RUNTIME_SETTINGS, SETTING_LABELS, env_var_name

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
        "Allow public signup", "Auto-approve signups", "Per-server queue factor",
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
    assert 'aria-label="More about Per-server queue factor (queue_per_server_factor)"' in html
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
    html = _page()
    for _name, title, blurb, keys in web_module._ROUTING_GROUPS:
        heading = _heading(title)
        assert heading in html
        assert _rendered(blurb) in html
        # The group's first key is editable inside that card, and its table is wrapped for the
        # no-JS horizontal scroll (#68).
        anchor = html.find(heading)
        assert anchor < html.find(f'name="{keys[0]}"'), title
        assert 'class="table-scroll"' in html[anchor:anchor + 400], title
    assert _heading("Routing & system") not in html


def test_both_log_knobs_share_the_logging_card_and_other_is_empty():
    """#236: `slow_response_log_ms` had no tooltip prose and no group, so it fell through to the
    catch-all "Other" card as its only member. It now sits beside `log_level` with a description,
    which leaves "Other" empty — that card exists so an unclaimed key cannot vanish (#205), not
    to host a knob nobody grouped."""
    html = _page()
    logging_at = html.find(_heading("Logging"))
    next_card = html.find(_heading("Queueing & admission"))
    assert logging_at != -1 and next_card > logging_at

    card = html[logging_at:next_card]
    assert 'name="log_level"' in card and 'name="slow_response_log_ms"' in card
    assert "Slow response log threshold" in card

    # The badge carries prose, not just the identifier (#205's contract: prose + key + env name).
    # Jinja escapes the apostrophe in the tooltip attribute, hence `_rendered`.
    assert _rendered(
        "Log a warning when a response's first byte takes at least this many milliseconds."
    ) in card
    assert "0 turns the guard off" in card

    assert "<h2>Other</h2>" not in html, "a default instance should leave the catch-all card empty"


def test_no_runtime_key_is_left_unclaimed_by_the_cards():
    """Every runtime key is either in a routing group or owned by a dedicated card (notifications,
    the allow list, deployment, account signup). A key in neither place still renders, but only as
    a fail-safe — this is the assertion that caught #236's gap."""
    claimed = set(web_module._SETTING_HELP) | {
        k for _n, _t, _b, ks in web_module._ROUTING_GROUPS for k in ks
    }
    assert [k for k in RUNTIME_SETTINGS if k not in claimed] == []


def test_every_runtime_key_is_reachable_through_exactly_one_control():
    """No key may be dropped by the grouping, nor rendered twice (a duplicate would post twice).

    The four notification toggles are the only keys with two inputs, because each checkbox is
    preceded by its hidden "false" sentinel (#144).
    """
    html = _page()
    toggles = set(web_module._NOTIFY_TOGGLES)
    for key in RUNTIME_SETTINGS:
        expected = 2 if key in toggles else 1
        assert html.count(f'name="{key}"') == expected, key


def test_notification_keys_do_not_leak_into_the_routing_groups():
    """#144 owns the Notifications card; the routing groups must not duplicate its knobs."""
    html = _page()
    first_group = min(
        html.find(_heading(t)) for _n, t, _b, _k in web_module._ROUTING_GROUPS
    )
    assert first_group != -1
    toggles = set(web_module._NOTIFY_TOGGLES)
    for key in web_module._NOTIFY_KEYS:
        occurrences = [i for i in range(len(html)) if html.startswith(f'name="{key}"', i)]
        assert len(occurrences) == (2 if key in toggles else 1), key
        assert all(i < first_group for i in occurrences), key


def test_an_unclaimed_key_still_renders_in_other(monkeypatch):
    """The fail-safe card: a registry key no group claims must stay editable, not vanish."""
    groups = [g for g in web_module._ROUTING_GROUPS if g[0] != "scoring"]
    monkeypatch.setattr(web_module, "_ROUTING_GROUPS", tuple(groups))
    html = _page()
    assert "<h2>Other</h2>" in html
    assert 'name="score_w_tps"' in html
    assert "Score weight — throughput" in html


def test_ip_allowlist_textarea_has_a_label_and_a_badge():
    """The allow list had a paragraph and a bare textarea: no accessible name, no key/env."""
    html = _page()
    assert '<label for="ip_allowlist"><strong>Allowed client addresses</strong></label>' in html
    assert 'data-id="ip_allowlist · LLM_ROUTER_IP_ALLOWLIST"' in html
