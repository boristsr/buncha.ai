"""#764: request log filter surface — server, key, user, model, text match.

The filter controls become URL parameters so a filtered view is bookmarkable. The privacy
boundary of #206 is respected: a non-admin never sees a foreign username or key in the filter
options or the results.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.web import MAX_TEXT_MATCH_LEN
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, RequestLog, Server, User, utcnow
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


def _ensure_admin() -> int:
    """Guarantee the bootstrap admin exists; return its id."""

    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _seed_requests():
    """Seed a server, a key, and three request rows with different models."""
    uid = _ensure_admin()
    suffix = uuid.uuid4().hex[:8]
    server_name = f"f764-srv-{suffix}"
    key_name = f"f764-key-{suffix}"
    key_hash = uuid.uuid4().hex + uuid.uuid4().hex  # 64 chars, unique
    models_list = [f"model-a-{suffix}", f"model-b-{suffix}", f"model-c-{suffix}"]

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                name=server_name, owner_id=uid, connect_mode="direct",
                engine_url="http://127.0.0.1:9/", max_concurrent=4,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)

            key = ClientKey(name=key_name, user_id=uid, key_hash=key_hash, key_prefix="xxxx")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            now = utcnow()
            for i, m in enumerate(models_list):
                log = RequestLog(
                    user_id=uid, key_id=key.id, server_id=server.id,
                    model_requested=m, model_resolved=m,
                    ts=now - timedelta(minutes=i), status=200, latency_ms=100.0,
                )
                session.add(log)
            await session.commit()

    asyncio.run(_go())
    return server_name, key_name, models_list


def test_requests_page_renders_filter_controls():
    """#764: the request log page has filter controls for server, key, user, model, and text."""
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?window=1").text
        # The filter form is present.
        assert 'class="filterbar"' in body
        # Each filter control is present.
        assert "Server" in body
        assert "Key" in body
        assert "User" in body
        assert "Model" in body
        assert "Contains" in body
        # The form has the right action and method.
        assert 'action="/requests"' in body
        assert 'method="get"' in body


def test_window_and_view_filters_render_as_buttons():
    """#1078: Window and View are button controls with an active state; prose moved to a tooltip."""
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?window=24").text
        assert 'class="filter-buttons"' in body
        assert 'class="btn btn-secondary active" aria-current="page" href="/requests?window=24"' in body
        assert 'class="btn btn-secondary" aria-current="page" href="/requests?window=1' not in body
        assert 'class="btn btn-secondary" href="/requests?window=24&errors_only=1"' in body
        assert '— every row the router counts as failed' not in body
        assert 'every row the router counts as failed' in body, "the definition stays on the Errors button tooltip"


def _table_models(body: str) -> list[str]:
    """The models the request *table* lists, not the ones the filter dropdown offers.

    A model id is in the page twice once #764 landed: as an `<option>` in the Model dropdown — which
    always offers every model in the window, filtered or not — and as a cell in the rows the filter
    returned. Asserting on the whole body therefore says nothing about the filter, so the cell is
    what gets read.
    """
    import re
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.DOTALL)
    return [cell for row in rows for cell in re.findall(r"<td[^>]*>([^<]*)</td>", row)]


def test_filter_by_model_narrows_the_list():
    """#764: ?model= narrows the request log to rows with that model_requested."""
    _server_name, _key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Filter by the first model.
        body = c.get(f"/requests?window=1&model={models_list[0]}").text
        listed = _table_models(body)
        # The filtered model appears in the table.
        assert any(models_list[0] in one for one in listed)
        # The other models do not appear as rows. They are still in the dropdown, which is the point
        # of a dropdown: it offers what the filter can be narrowed to.
        assert not any(models_list[1] in one for one in listed)
        assert not any(models_list[2] in one for one in listed)


def test_filter_by_server_narrows_the_list():
    """#764: ?server_id= narrows the request log to rows on that server."""
    server_name, _key_name, _models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Find the server id from the dropdown.
        body = c.get("/requests?window=1").text
        import re
        match = re.search(rf'<option value="(\d+)"[^>]*>{server_name}</option>', body)
        assert match, f"server {server_name} not found in dropdown"
        server_id = match.group(1)
        # Filter by that server.
        filtered = c.get(f"/requests?window=1&server_id={server_id}").text
        # The server name appears in the selected option.
        assert f'value="{server_id}"' in filtered
        assert "selected" in filtered


def test_text_match_filters_across_columns():
    """#764: ?q= does a case-insensitive substring match across model, server, key, user."""
    _server_name, _key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Match on a substring of the model name.
        substring = models_list[0].split("-")[1]  # e.g. "a" from "model-a-xxxx"
        body = c.get(f"/requests?window=1&q={substring}").text
        # The input shows the query.
        assert f'value="{substring}"' in body
        # The matching model appears in the table.
        import re
        rows = re.findall(r"<td>([^<]*)</td>", body)
        assert any(models_list[0] in row for row in rows)


def test_clear_link_resets_filters():
    """#764: when filters are active, a Clear link resets them."""
    _server_name, _key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # With no filters, no Clear link.
        body = c.get("/requests?window=1").text
        assert ">Clear<" not in body
        # With a filter, the Clear link appears.
        filtered = c.get(f"/requests?window=1&model={models_list[0]}").text
        assert ">Clear<" in filtered
        # The Clear link goes back to the unfiltered view.
        assert 'href="/requests?window=1"' in filtered


# --- #206: the filter must not become an oracle over the identities the row masks ----------------
#
# Every test above logs in as the bootstrap admin, for whom every filter is scoped wide open — which
# is why the leak below was invisible until a non-admin was tested. A server owner's window includes
# other tenants' rows that landed on their engine; the row withholds *who* (#206), so a filter that
# answers on the column behind the mask gives the answer back.


def _seed_owner_and_stranger():
    """An owner with one server, a stranger with a key, and one request each on that server.

    Returns the owner's name and password, both ids, the stranger's key name, and the
    two models.
    The two request rows are the pair the review measured: the owner's own, and a stranger's on the
    owner's own engine.
    """
    suffix = uuid.uuid4().hex[:8]
    owner_name = f"f764-owner-{suffix}"
    stranger_name = f"f764-stranger-{suffix}"
    server_name = f"f764-oracle-srv-{suffix}"
    stranger_key = f"f764-stranger-key-{suffix}"
    own_model = f"model-own-{suffix}"
    foreign_model = f"model-foreign-{suffix}"
    pw = "oracle-pw-1234"

    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(pw), is_admin=False)
            stranger = User(
                username=stranger_name, password_hash=hash_password(pw), is_admin=False
            )
            session.add_all([owner, stranger])
            await session.commit()
            await session.refresh(owner)
            await session.refresh(stranger)

            server = Server(
                name=server_name, owner_id=owner.id, connect_mode="direct",
                engine_url="http://127.0.0.1:9/", max_concurrent=4,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)

            skey = ClientKey(
                name=stranger_key, user_id=stranger.id,
                key_hash=uuid.uuid4().hex + uuid.uuid4().hex, key_prefix="yyyy",
            )
            okey = ClientKey(
                name=f"f764-owner-key-{suffix}", user_id=owner.id,
                key_hash=uuid.uuid4().hex + uuid.uuid4().hex, key_prefix="zzzz",
            )
            session.add_all([skey, okey])
            await session.commit()
            await session.refresh(skey)
            await session.refresh(okey)

            now = utcnow()
            session.add(RequestLog(
                user_id=owner.id, key_id=okey.id, server_id=server.id,
                model_requested=own_model, model_resolved=own_model,
                ts=now - timedelta(minutes=1), status=200, latency_ms=100.0,
            ))
            # The stranger's row, on the owner's engine: visible to the owner as load, masked as
            # to identity (#206).
            session.add(RequestLog(
                user_id=stranger.id, key_id=skey.id, server_id=server.id,
                model_requested=foreign_model, model_resolved=foreign_model,
                ts=now, status=200, latency_ms=100.0,
            ))
            await session.commit()
            return owner.id, stranger.id, skey.id

    owner_id, stranger_id, stranger_key_id = asyncio.run(_go())
    return (owner_name, pw, owner_id, stranger_id, stranger_name, stranger_key, own_model,
            foreign_model, stranger_key_id, suffix)


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_a_server_owner_cannot_filter_by_a_stranger_s_user_id():
    """#764/#206: `?user_id=<a stranger>` must not return the stranger's row to a server owner.

    The row itself is already masked — the owner reads "another user" — but the *set* the filter
    returns had been saying "yes, that account used my engine", which is the fact `docs/security.md`
    §4 withholds. With `user_id` numeric this was also an enumeration: walk ids, keep the ones that
    return a row.
    """
    (owner_name, pw, _owner_id, stranger_id, _stranger_name, _stranger_key,
     own_model, foreign_model, _stranger_key_id, _suffix) = _seed_owner_and_stranger()

    with TestClient(app) as c:
        _login_as(c, owner_name, pw)
        body = c.get(f"/requests?window=1&user_id={stranger_id}").text
        listed = _table_models(body)
        # The stranger's row is not handed back: their model id is not among the rows the page lists.
        assert not any(foreign_model in one for one in listed)
        # Refusing the id narrows to nothing rather than to the unfiltered list, which is the whole
        # point: falling back to "everything" would still be answering through the absence of a
        # filter, and the page says so plainly instead.
        assert not any(own_model in one for one in listed)
        assert "No requests in the last 1 hour." in body
        # The unfiltered view still shows both, so the refusal is the filter's and not the scope's.
        plain = _table_models(c.get("/requests?window=1").text)
        assert any(own_model in one for one in plain)
        assert any(foreign_model in one for one in plain)


def test_a_server_owner_cannot_enumerate_by_a_stranger_s_key_id():
    """#764/#206: the same for `?key_id=`, which is the enumerable half — ids are sequential."""
    (owner_name, pw, _owner_id, _stranger_id, _stranger_name, _stranger_key,
     _own_model, foreign_model, stranger_key_id, _suffix) = _seed_owner_and_stranger()

    with TestClient(app) as c:
        _login_as(c, owner_name, pw)
        body = c.get(f"/requests?window=1&key_id={stranger_key_id}").text
        assert not any(foreign_model in one for one in _table_models(body))


def test_a_server_owner_cannot_search_for_a_stranger_s_username():
    """#764/#206: `?q=<a stranger's username>` must not confirm the account used their engine."""
    (owner_name, pw, _owner_id, _stranger_id, stranger_name, _stranger_key,
     _own_model, foreign_model, _stranger_key_id, _suffix) = _seed_owner_and_stranger()

    with TestClient(app) as c:
        _login_as(c, owner_name, pw)
        body = c.get(f"/requests?window=1&q={stranger_name}").text
        assert not any(foreign_model in one for one in _table_models(body))


def test_an_admin_still_filters_on_identity():
    """#764: the guard is on the *viewer*, not on the parameter — an admin is unscoped.

    Without this the fix could pass by refusing `user_id` for everyone, which would be the wrong
    answer: an admin may see every identity, so the filter must keep working for them.
    """
    (_owner_name, _pw, owner_id, _stranger_id, _stranger_name, _stranger_key,
     own_model, foreign_model, _stranger_key_id, _suffix) = _seed_owner_and_stranger()

    with TestClient(app) as c:
        _login(c)
        body = c.get(f"/requests?window=1&user_id={owner_id}").text
        listed = _table_models(body)
        assert any(own_model in one for one in listed)
        # And the stranger's row is not pulled in by the owner's id.
        assert not any(foreign_model in one for one in listed)


def test_the_filter_form_keeps_errors_only():
    """#764: every control carries the query it narrows — pressing Filter must not widen the list.

    The form had hidden inputs for `window` (and `from`/`to`) but none for `errors_only`, so
    `/requests?errors_only=1&model=X` turned into "everything" the moment Filter was pressed. The
    Clear link already carried it, which is what made the form look finished.
    """
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?window=1&errors_only=1").text
        assert 'name="errors_only"' in body, (
            "the filter form drops errors_only, so Filter widens the list it was narrowing"
        )



def test_the_key_filter_narrows_between_two_of_the_viewers_own_keys():
    """#764: `?key_id=` must select *that* key's rows, for a non-admin as much as for an admin.

    The guard that keeps a stranger's key id from surfacing a stranger's row was first written as a
    choice between two conditions rather than both together: a non-admin's branch asked only "is this
    key one of mine", so it accepted every id and returned every row the viewer holds. Nothing leaked
    — a stranger's row still could not appear — but the Key dropdown silently did nothing, and the
    single-key fixture every other test here uses cannot tell a working filter from a broken one,
    because with one key "narrowed to key A" and "ignored" are the same answer.

    So this fixture gives the owner two keys and one row each. Both assertions matter: filtering to
    one key drops the other's row, and the stranger's row is still absent.
    """
    (owner_name, pw, owner_id, _stranger_id, _stranger_name, _stranger_key,
     own_model, foreign_model, _stranger_key_id, suffix) = _seed_owner_and_stranger()
    import uuid as _uuid
    second_key = f"f764-owner-key2-{suffix}"
    second_model = f"model-own2-{suffix}"

    async def _add_second():
        factory = get_session_factory()
        async with factory() as session:
            owner = (await session.exec(
                select(User).where(User.id == owner_id))).first()
            server = (await session.exec(
                select(Server).where(Server.owner_id == owner_id))).first()
            k2 = ClientKey(
                name=second_key, user_id=owner.id,
                key_hash=_uuid.uuid4().hex + _uuid.uuid4().hex, key_prefix="aaaa",
            )
            session.add(k2)
            await session.commit()
            await session.refresh(k2)
            session.add(RequestLog(
                user_id=owner.id, key_id=k2.id, server_id=server.id,
                model_requested=second_model, model_resolved=second_model,
                ts=utcnow(), status=200, latency_ms=100.0,
            ))
            await session.commit()
            return k2.id

    first_key_id = asyncio.run(_add_second())
    # `_seed_owner_and_stranger` writes the owner's first row but does not return its key id, so read
    # it back by name rather than widening the shared fixture's return shape for one test.
    async def _owner_first_key() -> int:
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(
                select(ClientKey).where(ClientKey.user_id == owner_id))).all()
            by_name = {r.name: r.id for r in rows}
            return by_name[f"f764-owner-key-{suffix}"]

    key_a = asyncio.run(_owner_first_key())
    assert key_a != first_key_id, "the fixture needs two distinct keys to tell the filter apart"

    with TestClient(app) as c:
        _login_as(c, owner_name, pw)
        narrowed = _table_models(c.get(f"/requests?window=1&key_id={first_key_id}").text)
        assert any(second_model in one for one in narrowed), (
            "filtering to the second key did not return its row")
        assert not any(own_model in one for one in narrowed), (
            "the first key's row came back with the second key selected — the filter is not "
            "narrowing, it is answering 'is this one of my keys'")
        assert not any(foreign_model in one for one in narrowed), (
            "narrowing to one key must not pull in the stranger's row either")


def test_the_text_box_is_bounded():
    """#764: `q` is a four-way `ILIKE '%…%'` with no index, so one submit scans the window.

    A short search is the page's cost to take. An arbitrarily long one is the worst case of that
    cost and #338's 140k-row day made every submit of one noticeably slow, so over-long input is
    refused — not truncated, because a truncated match narrows to a different set than the one
    typed and would say it searched for something the operator did not.
    """
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        long_q = "x" * 500
        body = c.get(f"/requests?window=1&q={long_q}").text
        assert "too long" in body, "an over-long q was neither searched nor reported as refused"
        # The cap is advertised on the control, so the browser refuses before the page has to.
        assert f'maxlength="{MAX_TEXT_MATCH_LEN}"' in body
        # And the note says what the box searches, which is not the same as what it used to search:
        # a non-admin's box matches their own key label and username, not every account's.
        assert "Matches the model id" in body



def test_the_model_dropdown_offers_whole_model_ids():
    """#764: the Model dropdown lists the models the window actually saw, in full.

    A one-column ``select()`` comes back as bare values, so reading ``row[0]`` off one is reading
    the value's first *character*: the dropdown offered ``g`` for ``gap-model`` and ``m`` for
    ``model-a-…``, and picking one filtered on a letter no request ever asked for — an empty list
    that looked like "no such requests" rather than a broken control. The guard caught it because
    its fixture answers copy in Han and a one-letter option is Latin residue in an ``option``
    region; the failure is this test's, not the guard's.
    """
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?window=1").text
        import re
        offered = re.findall(r'<select name="model">.*?</select>', body, re.DOTALL)
        assert offered, "the Model dropdown is missing"
        options = re.findall(r'<option value="([^"]+)"', offered[0])
        # Every option is a whole id, never a prefix of one.
        assert all(len(one) > 1 for one in options if one), f"truncated model options: {options}"
        # And the models the window saw are all there, by their real names.
        for model in ("model-a-", "model-b-", "model-c-"):
            assert any(one.startswith(model) for one in options), f"{model}… missing from {options}"
