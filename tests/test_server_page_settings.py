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
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient

from llm_router.main import app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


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
    assert html.count('class="settings-group"') >= 5
    for legend in ("Identity", "Connection", "Sharing", "Model availability", "Engine API key"):
        assert f"<legend>{legend}</legend>" in html, f"missing settings group {legend!r}"


def test_settings_form_contract_unchanged():
    """Reorganising the card must not change what the form submits: same field names, same picker
    fallback, same save button — the existing POST handlers still apply verbatim."""
    _seed_server("contract-srv", peer="contractpeer")
    with TestClient(app) as c:
        _login(c)
        # share_q guarantees the peer is inside the candidate shortlist; without a query the
        # shortlist is only the 5 alphabetically-first users (#102).
        html = c.get("/servers", params={"share_q": "contractpeer"}).text

    for field in ('name="name"', 'name="engine_url"', 'name="max_concurrent"', 'name="node_type"',
                  'name="share_scope"', 'name="share_user_ids"', 'name="model_access_mode"',
                  'name="single_model_mode"', 'name="upstream_api_key"', 'name="clear_engine_key"'):
        assert field in html, f"form lost {field}"
    assert "Save settings" in html
    assert "span-all" in html  # the picker blocks span their group's full width


def test_model_selection_renders_when_models_exist():
    """With a model row in the DB, the Model availability group carries the compact selection
    chips (same name="model_selected" contract as before the re-grouping)."""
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

    assert 'name="model_selected"' in html
    assert "qwen-long-model-id-for-chip-fit" in html
    assert "No live models to select yet" not in html


def test_model_chips_are_compact_rectangles():
    """The 999px pills wrapped long engine model ids into big circular blobs; the model picker's
    chips must now be served with compact rectangle styling."""
    with TestClient(app) as c:
        css = c.get("/static/style.css")
        assert css.status_code == 200
        body = css.text

    assert ".model-access-picker .chip-check" in body
    rule = body.split(".model-access-picker .chip-check", 1)[1].split("}", 1)[0]
    assert "border-radius: 0.5rem" in rule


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
