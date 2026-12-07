"""#229: the model-price REST surface treats a dead model row as #168 treats a deleted profile.

`GET /admin/api/v1/models` used to select every `ServerModel` row with no tombstone filter and no join
to its server, and `PATCH` fetched it with `db.get`, which returns a tombstoned row like any other. On
the measured fleet half of what the API listed was a model that no longer exists, and pricing one
answered 200: money landed on a row nothing routes to (#88) and no page shows (#217), unfindable and
unfixable through the UI. There was also no way to unprice anything over the API at all, because a null
on `PATCH` means "leave that field alone".

The approved shape (#229's answer) is one rule over both halves of the pair — the model row and its
server must both be live — applied to the list and to every write, with `410 Gone` for a dead row and
`404` for an id that never existed, plus a dedicated `DELETE` route as the only API clear. One test per
behaviour, as the ticket asked.

#243 then changed *who* may use it: a price is the server owner's to set, so the surface is no longer
admin-only but ownership-scoped, with a deliberately wider read than write — an administrator lists the
whole fleet and prices only the servers they own. The last three tests here pin that split, including
#206's rule that a shared server contributes nothing to the grantee.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, ServerUser, ShareScope, User, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


USER_PASS = "costownerpwd1"


def _create_user(client: TestClient, username: str) -> int:
    """A normal account to own a server, so #243's ownership rule has two actors to compare."""
    r = client.post("/admin/api/v1/users", json={"username": username, "password": USER_PASS,
                                                 "is_admin": False})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": username, "password": USER_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _seed_for(owner_id: int, server_name: str, model_id: str) -> tuple[int, int]:
    """The same offline server plus one row, but owned by someone else (#243's foreign machine)."""

    async def _go() -> tuple[int, int]:
        async with get_session_factory()() as s:
            server = Server(
                owner_id=owner_id, name=server_name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner,
            )
            s.add(server)
            await s.commit()
            await s.refresh(server)
            row = ServerModel(server_id=server.id, model_id=model_id)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return server.id, row.id

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def _admin_id() -> int:
    async with get_session_factory()() as s:
        admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


def _seed(server_name: str, model_id: str) -> tuple[int, int]:
    """A direct server plus one discovered model row — (server_id, model_row_id).

    The cost surface only needs the rows to exist, so the engine url points at a closed port.
    """

    async def _go() -> tuple[int, int]:
        async with get_session_factory()() as s:
            server = Server(
                owner_id=await _admin_id(), name=server_name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner,
            )
            s.add(server)
            await s.commit()
            await s.refresh(server)
            row = ServerModel(server_id=server.id, model_id=model_id)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return server.id, row.id

    return asyncio.run(_go())


def _tombstone_model(row_id: int) -> None:
    """Stand in for discovery tombstoning a row (#88): the engine stopped advertising it."""

    async def _go() -> None:
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            assert row is not None
            row.deleted_at = utcnow()
            s.add(row)
            await s.commit()

    asyncio.run(_go())


def _tombstone_server(server_id: int) -> None:
    """Write the server tombstone directly instead of calling the cascade.

    `tombstone_server` drops the model rows with it, so the live-row-on-deleted-server state the
    maintainer asked the API to refuse (#229) cannot be produced through the public delete route — but
    the rule has to hold anyway, and a price written into that state is exactly the invisible money this
    ticket is about.
    """

    async def _go() -> None:
        async with get_session_factory()() as s:
            server = await s.get(Server, server_id)
            assert server is not None
            server.deleted_at = utcnow()
            s.add(server)
            await s.commit()

    asyncio.run(_go())


def _row(client: TestClient, row_id: int, *, audit: bool = False) -> dict:
    """The listed row for `row_id`, failing loudly when the listing does not carry it.

    Read as the caller in `client`, which is scoped (#243) — use :func:`_stored_price` when the point
    of the assertion is what the database holds rather than what this caller may see.
    """
    url = "/admin/api/v1/models?include_tombstoned=true" if audit else "/admin/api/v1/models"
    rows = {r["id"]: r for r in client.get(url).json()}
    assert row_id in rows, f"row {row_id} absent from the listing (audit={audit})"
    return rows[row_id]


def _stored_price(row_id: int) -> float | None:
    """The row's stored input price, straight from the database — the ground truth for a refusal."""

    async def _go() -> float | None:
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            assert row is not None
            return row.cost_in_per_mtok

    return asyncio.run(_go())


def test_the_list_hides_dead_rows_and_names_the_reason_when_asked():
    """Live means both halves live — the same rule the Costs page has used since #217 — and the audit
    query brings the dead ones back with which half is gone, because that is what an operator wants."""
    tag = uuid.uuid4().hex[:8]
    srv, row = _seed(f"cost-{tag}", f"live-model-{tag}")
    gone_row = _seed(f"cost-gone-{tag}", f"gone-model-{tag}")[1]
    _tombstone_model(gone_row)
    with TestClient(app) as c:
        _login(c)

        assert _row(c, row)["model"] == f"live-model-{tag}"
        listed = {r["id"] for r in c.get("/admin/api/v1/models").json()}
        assert gone_row not in listed
        # Both markers are null on everything the default listing returns.
        assert _row(c, row)["deleted_at"] is None
        assert _row(c, row)["server_deleted_at"] is None

        audit = _row(c, gone_row, audit=True)
        assert audit["deleted_at"] is not None
        assert audit["server_deleted_at"] is None
        # Audit mode adds rather than replaces: the live row is still there.
        assert _row(c, row, audit=True)["deleted_at"] is None

        c.delete("/admin/api/v1/servers/" + str(srv))  # cascades the row away, as before


def test_a_price_written_to_a_dead_row_is_gone_not_ok():
    """The measured bug: `PATCH` on a tombstoned row answered 200 and wrote the price. Now 410, with the
    row left untouched, so a client that priced dead rows today starts failing on purpose (#168's rule
    for deleted profiles, applied to model rows)."""
    tag = uuid.uuid4().hex[:8]
    srv, row = _seed(f"cost-dead-{tag}", f"dead-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        assert c.patch(f"/admin/api/v1/models/{row}",
                       json={"cost_in_per_mtok": 1.0}).status_code == 200

        _tombstone_model(row)
        assert c.patch(f"/admin/api/v1/models/{row}",
                       json={"cost_in_per_mtok": 0.77}).status_code == 410
        # Nothing was written: the price set while the row was live survives the refusal unchanged.
        audit = _row(c, row, audit=True)
        assert audit["cost_in_per_mtok"] == 1.0
        assert audit["deleted_at"] is not None

        c.delete("/admin/api/v1/servers/" + str(srv))


def test_a_price_written_to_a_row_on_a_deleted_server_is_gone_too():
    """The other half of the pair: a live row whose server is deleted belongs to a machine that is gone,
    so the API refuses it with the same 410 rather than storing money no page can show (#229)."""
    tag = uuid.uuid4().hex[:8]
    srv, row = _seed(f"cost-orphan-{tag}", f"orphan-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        _tombstone_server(srv)
        assert c.patch(f"/admin/api/v1/models/{row}",
                       json={"cost_out_per_mtok": 2.0}).status_code == 410
        assert _row(c, row, audit=True)["server_deleted_at"] is not None
        assert _row(c, row, audit=True)["cost_out_per_mtok"] is None


def test_an_unknown_row_id_is_not_found_not_gone():
    """410 means "this row exists and is dead"; an id that never existed stays 404, so the two codes keep
    telling a client different things."""
    with TestClient(app) as c:
        _login(c)
        assert c.patch("/admin/api/v1/models/999999",
                       json={"cost_in_per_mtok": 1.0}).status_code == 404
        assert c.delete("/admin/api/v1/models/999999/cost").status_code == 404


def test_delete_is_the_only_way_to_unprice_over_the_api():
    """`PATCH` stays partial — a null means "no change", which is what makes it partial — so clearing a
    price needed its own route (#229). Clearing is idempotent and clears all three columns."""
    tag = uuid.uuid4().hex[:8]
    srv, row = _seed(f"cost-clear-{tag}", f"clear-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        assert c.patch(f"/admin/api/v1/models/{row}", json={
            "cost_in_per_mtok": 1.5, "cost_cached_in_per_mtok": 0.15,
            "cost_out_per_mtok": 3.0}).status_code == 200

        # Sending null changes nothing — the partial-update rule is unchanged.
        partial = c.patch(f"/admin/api/v1/models/{row}",
                          json={"cost_in_per_mtok": None}).json()
        assert partial["cost_in_per_mtok"] == 1.5
        assert partial["cost_cached_in_per_mtok"] == 0.15

        cleared = c.delete(f"/admin/api/v1/models/{row}/cost")
        assert cleared.status_code == 200
        assert cleared.json()["cost_in_per_mtok"] is None
        assert cleared.json()["cost_cached_in_per_mtok"] is None  # #162 clears with the others
        assert cleared.json()["cost_out_per_mtok"] is None
        assert _row(c, row)["cost_in_per_mtok"] is None
        # Already unpriced: clearing again answers 200 with the same three nulls.
        assert c.delete(f"/admin/api/v1/models/{row}/cost").json()["cost_out_per_mtok"] is None

        c.delete("/admin/api/v1/servers/" + str(srv))


def test_delete_refuses_a_dead_row_rather_than_pretending_to_clear_it():
    """A dead row is not a row an operator is pricing, so `DELETE` refuses it with the same codes as
    `PATCH`; silently reporting a cleared price on a row no one can see would be worse than failing."""
    tag = uuid.uuid4().hex[:8]
    srv, row = _seed(f"cost-del-dead-{tag}", f"deldead-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        c.patch(f"/admin/api/v1/models/{row}", json={"cost_in_per_mtok": 2.0})
        _tombstone_model(row)
        assert c.delete(f"/admin/api/v1/models/{row}/cost").status_code == 410
        assert _row(c, row, audit=True)["cost_in_per_mtok"] == 2.0

        c.delete("/admin/api/v1/servers/" + str(srv))


def test_a_non_admin_sees_their_own_rows_and_nothing_else():
    """#243 moved this surface from admin-only to ownership-scoped. A normal user lists and prices the
    rows on servers they own; a row on somebody else's machine answers 404 for them, the same way the
    servers API hides an object that is not theirs, and the price stays exactly where it was."""
    tag = uuid.uuid4().hex[:8]
    admin_srv, admin_row = _seed(f"cost-admin-{tag}", f"admin-model-{tag}")
    user_name = f"cost-owner-{tag}"
    with TestClient(app) as c:
        _login(c)
        owner_id = _create_user(c, user_name)
        c.patch(f"/admin/api/v1/models/{admin_row}", json={"cost_in_per_mtok": 3.0})
    own_srv, own_row = _seed_for(owner_id, f"cost-own-{tag}", f"own-model-{tag}")

    with TestClient(app) as u:
        _login_as(u, user_name)
        ids = {r["id"] for r in u.get("/admin/api/v1/models").json()}
        assert ids == {own_row}, "an owner's listing is their own servers, not the fleet"
        assert admin_row not in {r["id"] for r in u.get(
            "/admin/api/v1/models?include_tombstoned=true").json()}, \
            "the audit query is scoped the same way — it is a wider view of *your* rows"

        assert u.patch(f"/admin/api/v1/models/{own_row}",
                       json={"cost_in_per_mtok": 0.5}).status_code == 200
        assert u.delete(f"/admin/api/v1/models/{own_row}/cost").status_code == 200

        assert u.patch(f"/admin/api/v1/models/{admin_row}",
                       json={"cost_in_per_mtok": 1.0}).status_code == 404
        assert u.delete(f"/admin/api/v1/models/{admin_row}/cost").status_code == 404
        assert _stored_price(admin_row) == 3.0, "the refusal wrote nothing"

    with TestClient(app) as c:
        _login(c)
        c.delete("/admin/api/v1/servers/" + str(admin_srv))
        c.delete("/admin/api/v1/servers/" + str(own_srv))


def test_an_admin_reads_every_price_but_prices_only_their_own():
    """The split the maintainer chose: fleet-wide read (an unpriced model is a hole in cost reporting),
    owner-only write. An admin who *can* read a foreign row is refused with 403 and the rule, because
    pretending the row does not exist would be a lie to somebody who can see it."""
    tag = uuid.uuid4().hex[:8]
    admin_srv, admin_row = _seed(f"cost-adm-{tag}", f"adm-model-{tag}")
    with TestClient(app) as c:
        _login(c)
        owner_id = _create_user(c, f"cost-holder-{tag}")
    foreign_srv, foreign_row = _seed_for(owner_id, f"cost-fgn-{tag}", f"fgn-model-{tag}")

    with TestClient(app) as c:
        _login(c)
        ids = {r["id"] for r in c.get("/admin/api/v1/models").json()}
        assert {admin_row, foreign_row} <= ids, "an admin still reads the whole fleet"

        refused = c.patch(f"/admin/api/v1/models/{foreign_row}", json={"cost_in_per_mtok": 2.5})
        assert refused.status_code == 403
        assert "Only the server's owner may price a model on it" in refused.json()["detail"]
        assert c.delete(f"/admin/api/v1/models/{foreign_row}/cost").status_code == 403
        assert _stored_price(foreign_row) is None, "a 403 wrote nothing"

        assert c.patch(f"/admin/api/v1/models/{admin_row}",
                       json={"cost_in_per_mtok": 1.25}).status_code == 200

        # #229 still outranks the ownership answer for an admin: a dead row says Gone, not Forbidden.
        _tombstone_model(foreign_row)
        assert c.patch(f"/admin/api/v1/models/{foreign_row}",
                       json={"cost_in_per_mtok": 9.0}).status_code == 410

        c.delete("/admin/api/v1/servers/" + str(admin_srv))

    async def _drop() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, foreign_srv)
            if srv is not None:
                srv.deleted_at = utcnow()
                s.add(srv)
                await s.commit()

    asyncio.run(_drop())


def test_every_price_row_says_whose_row_it_is():
    """#435: this listing is deliberately wider than the write, so an admin is shown rows it may not
    price — and nothing in the payload used to say which those were. An agent scripting a fleet therefore
    could not tell a routine edit from one that notifies a person, which is the difference #243 D's
    announcement rule turns on. The flag is the pre-call half of that honesty: the same question the `403`
    answers only after you tried."""
    tag = uuid.uuid4().hex[:8]
    admin_srv, admin_row = _seed(f"cost-flag-adm-{tag}", f"flag-adm-model-{tag}")
    user_name = f"cost-flag-owner-{tag}"
    with TestClient(app) as c:
        _login(c)
        owner_id = _create_user(c, user_name)
    foreign_srv, foreign_row = _seed_for(owner_id, f"cost-flag-fgn-{tag}", f"flag-fgn-model-{tag}")

    with TestClient(app) as c:
        _login(c)
        rows = {r["id"]: r for r in c.get("/admin/api/v1/models").json()}
        assert rows[admin_row]["owned_by_caller"] is True
        assert rows[foreign_row]["owned_by_caller"] is False, \
            "the fleet-wide read has to name the rows that are not the caller's"

        written = c.patch(f"/admin/api/v1/models/{admin_row}", json={"cost_in_per_mtok": 1.0})
        assert written.status_code == 200 and written.json()["owned_by_caller"] is True, \
            "a write answer repeats the flag, so the caller never has to re-derive it"

        # The flag and the scoping must agree: a normal account is never told its own row is foreign, and
        # never sees a foreign row at all.
        _login_as(c, user_name)
        mine = c.get("/admin/api/v1/models").json()
        assert {r["id"] for r in mine} == {foreign_row}
        assert all(r["owned_by_caller"] for r in mine), "an owner's own rows are never flagged foreign"

        # The audit query flags the dead half the same way: it is a wider view of *your* rows, not a
        # fleet-wide one, so a tombstoned row of the caller's still reads true.
        c.patch(f"/admin/api/v1/models/{foreign_row}", json={"cost_in_per_mtok": 2.0})
        _tombstone_model(foreign_row)
        audited = c.get("/admin/api/v1/models?include_tombstoned=true").json()
        dead = {r["id"]: r for r in audited if r["id"] == foreign_row}
        assert dead and dead[foreign_row]["owned_by_caller"] is True, \
            "tombstoning a model does not move who owns the row"

        _login(c)
        c.delete("/admin/api/v1/servers/" + str(admin_srv))
        c.delete("/admin/api/v1/servers/" + str(foreign_srv))


def test_a_shared_server_contributes_no_prices_to_the_grantee():
    """#206's rule applied to money: sharing a server makes its models routable for someone else, not
    priceable or even visible as an editing surface."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        owner_id = _create_user(c, f"cost-grantor-{tag}")
        grantee_id = _create_user(c, f"cost-grantee-{tag}")
    srv, row = _seed_for(owner_id, f"cost-shr-{tag}", f"shr-model-{tag}")

    async def _grant() -> None:
        async with get_session_factory()() as s:
            s.add(ServerUser(server_id=srv, user_id=grantee_id))
            await s.commit()

    asyncio.run(_grant())
    with TestClient(app) as g:
        _login_as(g, f"cost-grantee-{tag}")
        assert row not in {r["id"] for r in g.get("/admin/api/v1/models").json()}
        assert g.patch(f"/admin/api/v1/models/{row}",
                       json={"cost_in_per_mtok": 1.0}).status_code == 404
    assert _stored_price(row) is None

    async def _drop() -> None:
        async with get_session_factory()() as s:
            server = await s.get(Server, srv)
            if server is not None:
                server.deleted_at = utcnow()
                s.add(server)
                await s.commit()

    asyncio.run(_drop())
