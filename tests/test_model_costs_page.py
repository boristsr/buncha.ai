"""The model-costs page as a price list (#217), with #203's structural guarantees still pinned.

#203 fixed the structure: a six-column header over one merged `colspan="4"` cell, raw DB floats in the
inputs, and "blank the field and save" as the only way to unprice a model. That fix stays in force here —
one price per column under its own header, no merged cell, no thousands separator inside a field, and a
sub-cent price that survives a save.

#217 is about what the corrected markup still felt like to read: a wall of every `ServerModel` row, raw
decimals with no currency marker, no relationship between the two in-prices, no way to find the models you
had priced, and browser spinners on a money column. These tests pin the answers: prices printed as money
with an em dash for unpriced, rows grouped under their server, live rows only, search and priced/unpriced
filters, the cached discount stated where it belongs, the exact stored value kept in the edit field (and in
the display's `title`) so formatting can never reprice anything, and a visible result after saving.

#243 changed who the page is *for*: it was an admin page, and a price is now the server owner's to set.
A normal user sees and edits the servers they own, an administrator reads the whole fleet and gets an
editor only on servers they own, and a post naming a foreign row is refused with the rule instead of
silently ignored. The last three tests here pin that, plus #229's dead-row refusal finally applying to
the page as well as the API.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.web import _money
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, ShareScope, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _server(name: str) -> int:
    """An offline server row — nothing is probed, so the page lists only what we insert."""

    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            srv = Server(
                owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _model(server_id: int, model_id: str, **prices) -> int:
    """One model row on ``server_id`` carrying the given prices (None = unpriced)."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = ServerModel(
                server_id=server_id, model_id=model_id,
                cost_in_per_mtok=prices.get("cost_in"),
                cost_cached_in_per_mtok=prices.get("cost_cached"),
                cost_out_per_mtok=prices.get("cost_out"),
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _seed_row(model_id: str, **prices) -> tuple[int, int]:
    """One server hosting one model, the server named after the model (as before #217)."""
    srv = _server(model_id)
    return srv, _model(srv, model_id, **prices)


USER_PASS = "costpagepwd1"


def _other_user(client: TestClient, username: str) -> int:
    """A normal account, so the page has a foreign server to be read-only about (#243)."""
    r = client.post("/admin/api/v1/users", json={"username": username, "password": USER_PASS,
                                                 "is_admin": False})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _server_owned_by(owner_id: int, name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": username, "password": USER_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _row_prices(row_id: int) -> tuple[float | None, float | None, float | None]:
    async def _go() -> tuple:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ServerModel, row_id)
            return (row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok)

    return asyncio.run(_go())


def _row(page: str, model_id: str) -> str:
    """One row's markup — the display cells and the editor — located by its model cell."""
    start = page.index(f"<td>{model_id}")
    return page[start:page.index("</tr>", start)]


def _editor(page: str, row_id: int) -> str:
    """The edit form of one row, from its action to the end of the row."""
    start = page.index(f'action="/model-costs/{row_id}"')
    return page[start:page.index("</tr>", start)]


def test_prices_print_as_money_under_their_own_header():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"costs-ui-{tag}")
    model = f"priced-{tag}"
    priced = _model(srv, model, cost_in=1.5, cost_cached=0.15, cost_out=3.0)
    free_model = f"unpriced-{tag}"
    _model(srv, free_model)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

    # #203's structure: no merged cell, and every price under its own header. The label and its
    # closing tag are what is pinned, not the whole element: #219 gave headers a `title`, and
    # pinning the element would pin the tooltip wiring with it.
    assert 'colspan="4"' not in page
    for header in ('>Cost in ($/Mtok)</th>',
                   '>Cost cached in ($/Mtok)</th>',
                   '>Cost out ($/Mtok)</th>',
                   ">Actions</th>"):
        assert header in page
    assert "<th></th>" not in page

    row = _row(page, model)
    assert "$1.50" in row and "$0.15" in row and "$3.00" in row  # #217: money, not floats
    assert '<span class="tag tag-priced">priced</span>' in row
    assert page.count('class="tag tag-priced"') == 1, "only the priced row carries the chip"
    # An unpriced model is three em dashes — the unset state must not read as free.
    assert _row(page, free_model).count("—") == 3
    assert '<div class="table-scroll">' in page  # #68: no-JS horizontal scroll
    assert 'name="clear" value="1"' in _editor(page, priced)
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_the_editor_holds_the_exact_value_and_the_browser_stops_drawing_spinners():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"costs-float-{tag}")
    model = f"float-{tag}"
    row_id = _model(srv, model, cost_in=0.1 + 0.2, cost_cached=None, cost_out=1234.5)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

    editor = _editor(page, row_id)
    # The field is what a save sends, so it keeps bare digits: no separator, no float noise (#203).
    assert 'value="0.3"' in editor and "0.30000000000000004" not in editor
    assert 'value="1234.5"' in editor and "1,234.5" not in editor
    # Unpriced renders an empty field, not 0 — blank is the unset state (#162).
    assert 'name="cost_cached"' in editor and 'value=""' in editor
    # #217: a money column must not draw number-input spinners, and must not truncate a price.
    assert 'type="number"' not in editor and 'step=' not in editor
    assert 'type="text"' in editor and 'inputmode="decimal"' in editor
    # The display rounds a $1+ price to cents, so the exact stored value stays one hover away.
    assert "$1,234.50" in _row(page, model)
    assert 'title="Stored value: 1234.5"' in _row(page, model)
    assert "—" in _row(page, model) and 'title="Stored value: unset"' in _row(page, model)
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_the_cached_discount_is_stated_beside_the_cached_price():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"costs-disc-{tag}")
    disc, flat, nopair = f"disc-{tag}", f"flat-{tag}", f"nopair-{tag}"
    _model(srv, disc, cost_in=1.5, cost_cached=0.15, cost_out=3.0)
    _model(srv, flat, cost_in=2.0, cost_cached=2.0)
    _model(srv, nopair, cost_in=2.0, cost_cached=None)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

    # #162 defines the uncached premium as `in - cached in`; the page now states what that is.
    assert "saves 90%" in _row(page, disc)
    assert "no discount" in _row(page, flat)
    assert "saves" not in _row(page, nopair) and "no discount" not in _row(page, nopair)
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_the_discount_hint_never_claims_a_priced_cache_is_free():
    """Rounding a 99.99998 % pair up to "saves 100%" would say cached tokens cost nothing.

    The row that produced this while the page was being built prices a $1,234.5678 input against a
    $0.0025 cached input. A genuine 100% is still stated as 100% — that is what storing 0 means.
    """
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"costs-round-{tag}")
    extreme, free = f"extreme-{tag}", f"free-{tag}"
    _model(srv, extreme, cost_in=1234.5678, cost_cached=0.0025)
    _model(srv, free, cost_in=1.0, cost_cached=0.0)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

        assert "saves 99%" in _row(page, extreme)
        assert "saves 100%" not in _row(page, extreme)
        assert "saves 100%" in _row(page, free)
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_rows_are_grouped_under_the_server_that_hosts_them():
    tag = uuid.uuid4().hex[:8]
    one, two = f"grp-a-{tag}", f"grp-b-{tag}"
    srv_a, srv_b = _server(one), _server(two)
    _model(srv_a, f"model-a1-{tag}", cost_in=1.0)
    _model(srv_a, f"model-a2-{tag}")
    _model(srv_b, f"model-b1-{tag}")
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

    assert f"<h3>{one}" in page and f"<h3>{two}" in page
    assert "2 models" in page and "1 model" in page
    assert "· 1 priced" in page and "· 0 priced" in page
    # The Server column is redundant once each table sits under its server's heading.
    assert "<th>Server</th>" not in page
    # Each group links to itself, so "just this server" is one click.
    assert f'href="/model-costs?priced=all&server={srv_a}"' in page
    with TestClient(app) as c:
        for sid in (srv_a, srv_b):
            c.delete(f"/admin/api/v1/servers/{sid}")


def test_only_live_models_are_listed():
    """#217: the wall was half dead weight — 47 rows listed against the 22 models that exist.

    Every ``ServerModel`` row used to be listed, including tombstoned model rows and the rows of
    soft-deleted servers, which could not be priced at all because nothing routes to them.
    """
    tag = uuid.uuid4().hex[:8]
    live_srv = _server(f"live-{tag}")
    live_model = f"live-model-{tag}"
    _model(live_srv, live_model)
    gone_srv = _server(f"gone-{tag}")
    gone_row = _model(gone_srv, f"gone-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        c.delete(f"/admin/api/v1/servers/{gone_srv}")  # cascades the model row away
        page = c.get("/model-costs").text
        assert live_model in page
        assert f"gone-model-{tag}" not in page
        assert "(1 shown of 1 live · 0 priced)" in page
        assert f'action="/model-costs/{gone_row}"' not in page
        c.delete(f"/admin/api/v1/servers/{live_srv}")


def test_the_priced_filter_answers_which_models_have_a_price():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"filt-{tag}")
    priced_row = _model(srv, f"p-{tag}", cost_in=1.0)
    unpriced_row = _model(srv, f"u-{tag}")
    with TestClient(app) as c:
        _login(c)
        priced_only = c.get("/model-costs?priced=priced").text
        assert f'action="/model-costs/{priced_row}"' in priced_only
        assert f'action="/model-costs/{unpriced_row}"' not in priced_only
        assert "(1 shown of 2 live · 1 priced)" in priced_only

        unpriced_only = c.get("/model-costs?priced=unpriced").text
        assert f'action="/model-costs/{unpriced_row}"' in unpriced_only
        assert f'action="/model-costs/{priced_row}"' not in unpriced_only

        # The other chips stay reachable, and an unknown value falls back to showing everything.
        assert 'href="/model-costs?priced=all"' in priced_only
        assert "(2 shown of 2 live · 1 priced)" in c.get("/model-costs?priced=nope").text
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_the_search_box_matches_a_model_id_or_a_server_name():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"sea-{tag}")
    kept, dropped = f"qwen3-8b-{tag}", f"gemma-2b-{tag}"
    kept_row = _model(srv, kept, cost_in=1.0)
    dropped_row = _model(srv, dropped)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/model-costs?q=QWEN3-8B-{tag.upper()}").text
        assert f'action="/model-costs/{kept_row}"' in page
        assert f'action="/model-costs/{dropped_row}"' not in page
        assert "(1 shown of 2 live · 1 priced)" in page
        # The term survives the other filters, so searching and filtering compose. The macro emits
        # safe markup, so the ampersands in its href are written out as-is rather than escaped.
        assert f'href="/model-costs?priced=priced&q=QWEN3-8B-{tag.upper()}"' in page
        assert f'name="q" value="QWEN3-8B-{tag.upper()}"' in page

        # Matching on the server name keeps that server's whole set.
        by_server = c.get(f"/model-costs?q=sea-{tag}").text
        assert f'action="/model-costs/{kept_row}"' in by_server
        assert f'action="/model-costs/{dropped_row}"' in by_server
        # No match is an empty state with a way back, not a blank page.
        empty = c.get("/model-costs?q=zzz-none").text
        assert "No live model matches this filter" in empty
        assert 'href="/model-costs"' in empty
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_saving_says_what_landed():
    """#217 asked for feedback after Save; this pins that the message reaches the page."""
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"flash-{tag}")
    row_id = _model(srv, f"flash-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "csrf_token": _csrf(c)}, follow_redirects=True)
        assert "Cost updated." in r.text
        assert 'class="flash flash-success"' in r.text
        assert "Costs cleared." in c.post(f"/model-costs/{row_id}",
                                          data={"clear": "1", "csrf_token": _csrf(c)},
                                          follow_redirects=True).text
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_saving_keeps_the_filter_you_were_working_in():
    """Save used to redirect to a bare `/model-costs` — which is why the ticket said there was no result.

    The flash was always there, but it landed on the unfiltered page. On the *priced* filter that made
    the row you had just priced disappear from the list you were working in, so saving looked like
    nothing had happened. Each row's form carries its filter back, and the redirect keeps it.
    """
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"keep-{tag}")
    model, hidden = f"kept-{tag}", f"hidden-{tag}"
    row_id = _model(srv, model)
    _model(srv, hidden)
    with TestClient(app) as c:
        _login(c)
        filtered = c.get(f"/model-costs?server={srv}&priced=unpriced&q={model}").text
        assert f'action="/model-costs/{row_id}"' in filtered
        editor = _editor(filtered, row_id)
        assert 'name="back_priced" value="unpriced"' in editor
        assert f'name="back_q" value="{model}"' in editor
        assert f'name="back_server" value="{srv}"' in editor
        # An unfiltered page hands back nothing to narrow by, so Save cannot invent a server filter.
        assert 'name="back_server"' not in _editor(c.get("/model-costs").text, row_id)

        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "2.0", "cost_out": "4.0",
                         "back_priced": "unpriced", "back_q": model, "back_server": str(srv),
                         "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == f"/model-costs?priced=unpriced&server={srv}&q={model}"

        # Now the row is priced, so it leaves the *unpriced* filter — and the flash that says so is on
        # that filtered page, with a count that moved.
        after = c.get(r.headers["location"]).text
        assert "Cost updated." in after
        assert "(0 shown of 2 live · 1 priced)" in after
        assert f'action="/model-costs/{row_id}"' not in after
        # The priced view is one click away and does show it.
        assert f'action="/model-costs/{row_id}"' in c.get(f"/model-costs?priced=priced&q={model}").text
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_a_sub_cent_price_survives_a_save():
    tag = uuid.uuid4().hex[:8]
    srv = _server(f"cent-{tag}")
    row_id = _model(srv, f"cent-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        c.post(f"/model-costs/{row_id}",
               data={"cost_in": "0.0025", "cost_cached": "0.0001", "cost_out": "0.02",
                     "csrf_token": _csrf(c)}, follow_redirects=False)
        assert _row_prices(row_id) == (0.0025, 0.0001, 0.02)
        page = c.get("/model-costs").text
        assert "$0.0025" in page and "$0.0001" in page and "$0.02" in page
        assert "saves 96%" in _row(page, f"cent-model-{tag}")
        assert 'value="0.0025"' in _editor(page, row_id)
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_clear_button_unprices_all_three_fields():
    tag = uuid.uuid4().hex[:8]
    srv, row_id = _seed_row(f"costs-clear-{tag}")
    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(row_id) == (1.5, 0.15, 3.0)

        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "clear": "1", "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(row_id) == (None, None, None)
        assert "Costs cleared." in c.get("/model-costs").text
        # The field-by-field blank-means-clear contract still holds.
        c.post(f"/model-costs/{row_id}",
               data={"cost_in": "", "cost_cached": "0.2", "cost_out": "3.0",
                     "csrf_token": _csrf(c)}, follow_redirects=False)
        assert _row_prices(row_id) == (None, 0.2, 3.0)
        c.delete(f"/admin/api/v1/servers/{srv}")


def test_servers_page_model_table_formats_prices():
    tag = uuid.uuid4().hex[:8]
    model_id = f"costs-srv-{tag}"
    srv, _row_id = _seed_row(model_id, cost_in=1234.5678, cost_out=0.0025)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/servers?filter={model_id}").text
    assert '>Cost in / out ($/Mtok)</th>' in page
    assert "1,234.5678 / 0.0025" in page
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{srv}")


# ------------------------------------------------------------------ ownership (#243)
def test_an_owner_sees_their_own_servers_and_prices_them():
    """The page is no longer an admin page: a signed-in user reads the servers they own and edits them.
    A foreign server is not merely uneditable here — it is absent, the same scope the API applies."""
    tag = uuid.uuid4().hex[:8]
    admin_srv, admin_model = f"costpg-a-{tag}", f"pgadmin-{tag}"
    admin_row = _model(_server(admin_srv), admin_model, cost_in=9.0)
    with TestClient(app) as c:
        _login(c)
        owner_id = _other_user(c, f"costpg-owner-{tag}")
    own_srv = _server_owned_by(owner_id, f"costpg-own-{tag}")
    own_row = _model(own_srv, f"pgown-{tag}")

    with TestClient(app) as u:
        _login_as(u, f"costpg-owner-{tag}")
        page = u.get("/model-costs").text
        assert f"costpg-own-{tag}" in page and admin_srv not in page
        assert f'action="/model-costs/{own_row}"' in page, "their own row is editable"
        assert 'action="/model-costs/99999999"' not in page

        r = u.post(f"/model-costs/{own_row}", data={"cost_in": "0.4", "csrf_token": _csrf(u)},
                   follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(own_row)[0] == 0.4

        # A crafted post naming the admin's row is refused rather than silently ignored: the flash
        # says who owns it, and the stored price is untouched.
        refused = u.post(f"/model-costs/{admin_row}", data={"cost_in": "0.1",
                                                            "csrf_token": _csrf(u)},
                         follow_redirects=False)
        assert refused.status_code == 303
        assert _row_prices(admin_row)[0] == 9.0, "a normal user's POST cannot reach a foreign row"
        assert "may price a model on it" in u.get("/model-costs").text, \
            "the flash carries the rule (#243); the apostrophe is HTML-escaped, so match the rest"
    with TestClient(app) as c:
        _login(c)
        c.delete(f"/admin/api/v1/servers/{admin_srv}")
    with TestClient(app) as u:
        _login_as(u, f"costpg-owner-{tag}")
        u.delete(f"/admin/api/v1/servers/{own_srv}")


def test_an_admin_reads_a_foreign_server_without_being_offered_an_editor():
    """Fleet-wide read, owner-only write: the foreign group is listed with its money and a sentence
    saying why it cannot be priced, and the editor is not rendered at all — a button that can only be
    refused would read as a broken control."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        owner_id = _other_user(c, f"costpg-fgn-{tag}")
        admin_srv, admin_row = _seed_row(f"costpg-mine-{tag}")
    foreign_srv = _server_owned_by(owner_id, f"costpg-foreign-{tag}")
    foreign_row = _model(foreign_srv, f"costpg-foreign-model-{tag}", cost_in=2.5)

    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text
        assert f"costpg-foreign-{tag}" in page, "an admin still reads the fleet"
        assert "Read-only: this server belongs to another account" in page
        assert f'action="/model-costs/{foreign_row}"' not in page
        assert f'action="/model-costs/{admin_row}"' in page, "their own server keeps its editor"
        assert "owner only" in page

        # The hidden form is a rule, not a convenience: a crafted post is refused and writes nothing.
        r = c.post(f"/model-costs/{foreign_row}",
                   data={"cost_in": "1.0", "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(foreign_row)[0] == 2.5
        assert "may price a model on it" in c.get(
            "/model-costs").text, "the flash carries the same sentence the API answers with"

    with TestClient(app) as c:
        _login(c)
        c.delete(f"/admin/api/v1/servers/{admin_srv}")
    with TestClient(app) as u:
        _login_as(u, f"costpg-fgn-{tag}")
        u.delete(f"/admin/api/v1/servers/{foreign_srv}")


def test_the_page_refuses_a_dead_row_the_way_the_api_does():
    """#229's rule was enforced over the API but not the page, so the two disagreed about pricing a
    model no engine advertises. The page now refuses it too, and leaves the stored price alone."""
    tag = uuid.uuid4().hex[:8]
    srv, row_id = _seed_row(f"costs-dead-{tag}", cost_in=1.5)
    with TestClient(app) as c:
        _login(c)
        c.get("/model-costs")
        async def _tombstone() -> None:
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(ServerModel, row_id)
                row.deleted_at = utcnow()
                session.add(row)
                await session.commit()

        asyncio.run(_tombstone())
        r = c.post(f"/model-costs/{row_id}", data={"cost_in": "7.0", "csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(row_id)[0] == 1.5
        assert "no longer advertised by its engine" in c.get("/model-costs").text
        c.delete(f"/admin/api/v1/servers/{srv}")


# --------------------------------------------------------------------------- #785: a price finer than the column
def test_money_deepens_a_price_finer_than_its_own_depth():
    """`$0.000012`/Mtok is a legal row and must not print the cell a free model prints.

    The price fields are bounded `ge=0.0` with no precision floor (`schemas/admin.py`), so a
    twelve-millionths price exists; at #217's four decimals it rendered `$0.00`, which is the
    number free prints — and #217's whole reason for printing an em dash for unpriced is that a
    zero in this column is a claim about money, not a formatting choice.
    """
    assert _money(0.000012) == "$0.000012"
    assert _money(0.0000004) == "$0.0000004"
    assert _money(1e-9) == "$0.000000001"


def test_a_price_the_column_cannot_show_says_so_instead_of_printing_zero():
    """Past twelve places the deepening gives up, and the honest answer is a bound, not `$0.00`."""
    assert _money(1e-13) == "< $0.0001"


@pytest.mark.parametrize(("value", "printed"), [
    (None, "—"),          # unset, and distinct from every price below
    (0.0, "$0.00"),       # stored zero is a real price: free, not "too small to show"
    (0.1, "$0.10"),       # #217's cents floor keeps the column aligned
    (0.0025, "$0.0025"),
    (0.0009, "$0.0009"),  # the deepest value the old four-decimal rule already showed
    (1.5, "$1.50"),
    (1234.5, "$1,234.50"),
])
def test_the_depth_and_its_neighbours_print_exactly_as_they_did(value, printed):
    """#785 widens the deepening for one population; every other value is byte-identical."""
    assert _money(value) == printed


def test_the_costs_page_prints_a_sub_cent_row_as_a_price():
    """The report is about a page, so the page is the witness."""
    tag = uuid.uuid4().hex[:8]
    model = f"micro-{tag}"
    srv, row_id = _seed_row(model, cost_in=0.000012, cost_cached=0.0000004, cost_out=0.000024)
    try:
        with TestClient(app) as c:
            _login(c)
            page = c.get("/model-costs").text
        row = _row(page, model)
        assert "$0.000012" in row and "$0.0000004" in row and "$0.000024" in row, row[:400]
        # No cell in the row reads as plain zero — `$0.000012` is allowed, `$0.00` is not.
        assert not re.search(r">\s*\$0\.00\s*<", row), "a priced row printed the cell a free model prints"
        # #217's tooltip still carries the exact row, so the deepening is readability only, and
        # the edit field holds the stored value verbatim (#203), so a save cannot reprice it.
        assert "Stored value: 0.000012" in row
        assert 'value="0.000012"' in _editor(page, row_id)
    finally:
        with TestClient(app) as c:
            _login(c)
            c.delete(f"/admin/api/v1/servers/{srv}")
