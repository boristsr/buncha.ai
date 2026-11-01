"""Server-page presentation fixes (#102).

Three defects from the reporter's phone screenshot:

1. The expand summary rendered a literal `&amp;`: the template put an HTML entity *inside a Jinja
   expression* (`{{ 'Settings &amp; models' }}`), where autoescape escaped the `&` again into
   `&amp;amp;`. A plain `&` in the string lets autoescape emit the single entity the browser needs.
2. The expanded card was one long unstructured inline form (`inline-form` wrapping label after
   label); it now groups into labelled fieldsets (Identity / Connection / Sharing / Model
   availability / Engine API key). Field names and the submitted contract are unchanged, so every
   existing POST test still applies.
3. The sharing picker's candidate list dumped every user (no cap), and model-selection chips were
   999px pills that swelled into circular blobs around long model ids. The picker script now caps
   candidates to the closest MAX_CANDIDATES matches; the chips are compact rectangles (CSS).
   The scale follow-up (reporter: a hundreds-of-checkboxes initial DOM): the page no longer
   renders one fallback checkbox per user — grantees always render, candidates are a
   CANDIDATE_LIMIT shortlist, further matches stream from GET /users/search (JS) or a page-level
   no-JS search form (?share_q=), keeping the card DOM proportional to grants + 5.

Like the other page tests here, the JS-side cap cannot be executed under TestClient, so the script
is asserted as served content; the server-rendered contract is asserted on the page itself.

#140 is the maintainer's overhaul of the same card: enable/disable is a slider switch (not a
text link); the Single-model-mode explanation paragraph became a "?" tooltip badge (the #76
affordance); Connection / Sharing / Model availability are collapsible subsections whose state
ui.js remembers; the model picker's boxy "checkbox buttons" are plain checkbox rows; and the
scattered Save / Delete / Refresh links are one deliberate action row (primary Save, secondary
Refresh models / Regenerate token, destructive Delete server separated right). The submitted
contract (field names, POST handlers) is again unchanged. #149 then folded the standalone
Engine API key group *into* the Connection subsection — the key is part of how the router
reaches the engine — as plain fields, with the key state shown in the collapsed summary.
"""
from __future__ import annotations

import asyncio
import os
import re

from fastapi.testclient import TestClient

from llm_router.main import app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _card_window(html: str, server_name: str) -> str:
    """Slice one live server card out of the page: from its name to the next live card (or the
    end of the live list). Lets a test assert what *this* card renders even though the shared
    test DB keeps other cards on the page."""
    start = html.find(f"<strong>{server_name}</strong>")
    assert start != -1, f"{server_name} card missing"
    nxt = html.find('class="card server-card server-row"', start + 1)
    tomb = html.find('class="card server-card server-deleted"', start + 1)
    ends = [e for e in (nxt, tomb) if e != -1]
    return html[start:min(ends)] if ends else html[start:]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _seed_server(name: str, peer: str | None = None) -> None:
    with TestClient(app) as c:
        _login(c)
        r = c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel", "csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code in (200, 303)  # the register handler renders the page back
        if peer:
            # A peer gives the sharing picker something to render (no candidates → no checkboxes).
            c.post("/users", data={"username": peer, "password": "peerpassword",
                                   "csrf_token": _csrf(c)}, follow_redirects=False)


def test_summary_ampersand_is_escaped_exactly_once():
    """The card toggle must reach the browser as a single `&amp;` entity (rendered '&'), never as
    the doubled `&amp;amp;` the old template produced (which printed "&amp;" verbatim)."""
    _seed_server("ampersand-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    assert "Settings &amp; models" in html
    assert "&amp;amp;" not in html


def test_settings_grouped_into_labelled_sections():
    _seed_server("grouped-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    assert 'class="server-form"' in html
    # #149: the Engine API key group was folded into Connection → four labelled groups per card.
    assert html.count('class="settings-group"') >= 4
    for legend in ("Identity", "Connection", "Sharing", "Model availability"):
        assert f"<legend>{legend}</legend>" in html, f"missing settings group {legend!r}"
    assert "<legend>Engine API key</legend>" not in html  # #149: plain fields, not a group

    # #140: Connection / Sharing / Model availability are collapsible subsections whose summaries
    # carry the current value; ui.js wires the "?" tooltips and remembers open/closed state.
    assert html.count('class="settings-subsection"') >= 3
    window = _card_window(html, "grouped-srv")
    for summary_text, section in (("Connection settings", "connection"),
                                  ("Sharing settings", "sharing"),
                                  ("Model availability", "models")):
        assert f'data-section="{section}"' in window, f"section {section!r} is not collapsible"
        assert summary_text in window
    assert "/static/ui.js" in html


def test_engine_key_fields_live_inside_the_connection_section():
    """#149: the engine key is part of *how the router reaches the engine*, so the key input and
    the Clear-stored-key checkbox sit inside the Connection subsection (not in their own group),
    and the collapsed Connection summary discloses a stored key."""
    with TestClient(app) as c:
        _login(c)
        r = c.post("/servers", data={"name": "connkey-srv", "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel", "upstream_api_key": "sk-149",
                                     "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code in (200, 303)
        html = c.get("/servers").text

    window = _card_window(html, "connkey-srv")
    assert "<legend>Engine API key</legend>" not in window
    key_at = window.find('name="upstream_api_key"')
    assert key_at != -1, "key input vanished"
    conn_at = window.find('data-section="connection"')
    share_at = window.find('data-section="sharing"')
    assert conn_at < key_at < share_at, "key fields are not inside the Connection subsection"
    assert "Clear stored key" in window
    assert "· key stored" in window  # collapsed summary keeps the key state visible


def test_settings_form_contract_unchanged():
    """Reorganising the card must not change what the form submits: same field names, same picker
    fallback, same save button — the existing POST handlers still apply verbatim."""
    _seed_server("contract-srv", peer="contractpeer")
    with TestClient(app) as c:
        _login(c)
        # share_q guarantees the peer is inside the candidate shortlist; #140 made the picker
        # search-driven, so without a query a card renders grantees + a hint only.
        html = c.get("/servers", params={"share_q": "contractpeer"}).text

    for field in ('name="name"', 'name="engine_url"', 'name="max_concurrent"', 'name="node_type"',
                  'name="share_scope"', 'name="share_user_ids"', 'name="model_access_mode"',
                  'name="single_model_mode"', 'name="upstream_api_key"', 'name="clear_engine_key"'):
        assert field in html, f"form lost {field}"
    assert "Save settings" in html
    assert "span-all" in html  # the picker blocks span their group's full width


def test_model_selection_renders_when_models_exist():
    """With a model row in the DB, the Model availability group carries the plain checkbox list
    (same name="model_selected" contract as before the re-grouping)."""
    _seed_server("chips-srv")

    async def _add_model() -> None:
        from sqlmodel import select

        from llm_router.db import get_session_factory
        from llm_router.models import ModelStatus, Server, ServerModel

        factory = get_session_factory()
        async with factory() as session:
            srv = (await session.exec(select(Server).where(Server.name == "chips-srv"))).first()
            assert srv is not None and srv.id is not None
            session.add(ServerModel(server_id=srv.id, model_id="qwen-long-model-id-for-chip-fit",
                                    status=ModelStatus.ready))
            await session.commit()

    asyncio.run(_add_model())

    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    window = _card_window(html, "chips-srv")
    assert 'name="model_selected"' in window
    assert '<ul class="model-select">' in window  # #140: plain rows, not pill buttons
    assert "qwen-long-model-id-for-chip-fit" in window
    assert "No live models to select yet" not in window


def test_model_selection_is_a_plain_checkbox_list():
    """#140 replaced the model picker's boxy "checkbox buttons" — even #102's compact pill tiles
    read as buttons to the maintainer — with plain checkbox rows: the chip override is gone from
    the CSS and .model-select rows stand in."""
    with TestClient(app) as c:
        css = c.get("/static/style.css")
        assert css.status_code == 200
        body = css.text

    assert ".model-access-picker .chip-check" not in body  # the pill/tile override is gone
    assert ".model-select {" in body
    rule = body.split(".model-select {", 1)[1].split("}", 1)[0]
    assert "list-style: none" in rule
    assert ".model-select label" in body  # long engine ids wrap inside the row
    assert "overflow-wrap: anywhere" in body.split(".model-select label", 1)[1].split("}", 1)[0]


def test_picker_script_caps_and_ranks_candidates():
    """#102: the served picker script must cap the visible candidates and drive further matches
    from the server-side search endpoint, so a router with hundreds of users shows
    ≤ MAX_CANDIDATES candidates at a time without preloading the rest."""
    with TestClient(app) as c:
        js = c.get("/static/share-picker.js")
        assert js.status_code == 200
        body = js.text

    assert "MAX_CANDIDATES = 5" in body
    assert "cands.slice(0, MAX_CANDIDATES)" in body
    assert "user-candidates-more" in body        # the collapsed "N more — keep typing" hint
    assert "/users/search" in body               # the endpoint-driven candidate source
    assert "searchRemote" in body and "rankOf" in body  # remote search + local optimistic ranking
    # #140: candidates are search-driven — an empty box lists nobody, just the hint.
    assert "type a username to search" in body


def test_enable_disable_is_a_slider_switch():
    """#140: the operator gate is a slider switch (role=switch, aria-checked tracks the flag),
    not a look-alike text link. The flip still POSTs the same #33/#124 form."""
    _seed_server("switch140-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
        window = _card_window(html, "switch140-srv")
        assert 'role="switch"' in window
        assert 'aria-checked="true"' in window      # registered servers start enabled
        assert 'class="switch switch-on"' in window  # knob right + green
        assert ">Enabled<" in window

        m = re.search(r'action="/servers/(\d+)/enabled"', window)
        assert m, "the switch form lost its POST endpoint"
        c.post(f"/servers/{int(m.group(1))}/enabled",
               data={"enabled": "false", "csrf_token": _csrf(c)}, follow_redirects=False)
        html = c.get("/servers").text
        window = _card_window(html, "switch140-srv")
        assert 'aria-checked="false"' in window     # knob left + red, word tracks state
        assert 'class="switch switch-on"' not in window
        assert ">Disabled<" in window
        assert 'action="/servers/' + m.group(1) + '/enabled"' in window


def test_single_model_mode_explanation_lives_behind_a_question_mark():
    """#140: the long greyed paragraph behind the Single-model-mode checkbox is gone; the
    description sits in a #76-style "?" badge (data-tip + ui.js tooltip)."""
    _seed_server("tip140-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    window = _card_window(html, "tip140-srv")
    assert 'class="tip"' in window
    assert 'data-tip="Run concurrent requests only for one model' in window
    assert "— one model resident at a time" not in html  # the old greyed paragraph is gone
    assert 'name="single_model_mode" value="true"' in window.replace("\n", " ")


def test_consistent_action_row_buttons():
    """#140: one deliberate action row — Save settings in the form's own action block, secondary
    Refresh models / Regenerate token, destructive Delete server separated to the right. The
    scattered bare text-link look-alikes are gone."""
    _seed_server("actions140-srv")  # a tunnel server: the regenerate button must show too
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    window = _card_window(html, "actions140-srv")
    assert 'class="form-actions"' in window and ">Save settings<" in window
    assert 'class="btn-secondary"' in window          # Refresh models + Regenerate token
    assert ">Refresh models<" in window
    assert ">Regenerate token<" in window
    assert 'class="inline server-delete"' in window   # the destructive action is separated…
    assert 'class="btn-danger"' in window and ">Delete server<" in window
    assert 'data-confirm="Delete server actions140-srv?' in window  # …and confirmation-gated (#281:
    # the prose is markup now, not a string inside an inline `onsubmit` handler)
    assert 'class="link' not in window  # no bare-link action buttons left on an owned card
