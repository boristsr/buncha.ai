"""Analytics grouped by user and by API key (#30): requests + tokens per account and per key,
verified against seeded RequestLog rows and the SSR / REST surfaces."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    CLIENT_CANCELLED,
    ClientKey,
    ConnectMode,
    RequestLog,
    Server,
    User,
    utcnow,
)
from llm_router.monitor import analytics
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _seed() -> dict:
    """Two accounts, three keys, and request rows with distinct counts / token sums.

    alice: key a1 (2 req, one a 500) + key a2 (1 req) -> 3 req, 1 error, 160 in / 920 out.
    bob:   key b1 (2 req)                              -> 2 req, 0 errors,   2 in /   4 out.
    """
    tag = uuid.uuid4().hex[:10]
    alice, bob = f"alice-{tag}", f"bob-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)

            u_a = User(username=alice, password_hash=hash_password("passw0rd123"), is_admin=False)
            u_b = User(username=bob, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add_all([u_a, u_b])
            await session.commit()
            await session.refresh(u_a)
            await session.refresh(u_b)

            def mk_key(user_id: int, name: str) -> ClientKey:
                return ClientKey(
                    user_id=user_id, name=name, key_hash=hash_token(generate_client_key()),
                    key_prefix="sk-lr-usage",
                )

            k_a1, k_a2, k_b1 = mk_key(u_a.id, f"a1-{tag}"), mk_key(u_a.id, f"a2-{tag}"), mk_key(u_b.id, f"b1-{tag}")
            session.add_all([k_a1, k_a2, k_b1])
            await session.commit()
            for k in (k_a1, k_a2, k_b1):
                await session.refresh(k)

            model = f"usage-{tag}"

            def log(key_id, user_id, status, latency, ptok, ctok) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=user_id, key_id=key_id, status=status, latency_ms=latency,
                    prompt_tokens=ptok, completion_tokens=ctok,
                )

            session.add_all([
                log(k_a1.id, u_a.id, 200, 1000, 100, 800),  # alice / a1 served
                log(k_a1.id, u_a.id, 500, 300, 50, 100),    # alice / a1 errored
                log(k_a2.id, u_a.id, 200, 200, 10, 20),     # alice / a2 served
                log(k_b1.id, u_b.id, 200, 400, 1, 2),       # bob / b1 served
                log(k_b1.id, u_b.id, 200, 600, 1, 2),       # bob / b1 served
            ])
            await session.commit()
            info.update(
                alice=alice, bob=bob, alice_id=u_a.id, bob_id=u_b.id,
                a1=k_a1.name, a2=k_a2.name, b1=k_b1.name,
            )

    asyncio.run(_go())
    return info


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- query layer
def test_usage_by_user_aggregates_requests_tokens_and_errors():
    info = _seed()
    rows = _run(lambda s: analytics.usage_by_user(s, since=utcnow() - timedelta(hours=1), limit=1000))
    a = next((r for r in rows if r["username"] == info["alice"]), None)
    b = next((r for r in rows if r["username"] == info["bob"]), None)
    assert a is not None and b is not None
    assert a["count"] == 3 and a["errors"] == 1
    assert a["prompt_tokens"] == 160 and a["completion_tokens"] == 920 and a["total_tokens"] == 1080
    assert b["count"] == 2 and b["errors"] == 0
    assert b["prompt_tokens"] == 2 and b["completion_tokens"] == 4 and b["total_tokens"] == 6


def test_usage_by_key_aggregates_requests_tokens_and_errors():
    info = _seed()
    rows = _run(lambda s: analytics.usage_by_key(s, since=utcnow() - timedelta(hours=1), limit=1000))
    a1 = next((r for r in rows if r["key_name"] == info["a1"]), None)
    a2 = next((r for r in rows if r["key_name"] == info["a2"]), None)
    b1 = next((r for r in rows if r["key_name"] == info["b1"]), None)
    assert a1 and a2 and b1
    assert a1["count"] == 2 and a1["errors"] == 1 and a1["total_tokens"] == 1050
    assert a2["count"] == 1 and a2["errors"] == 0 and a2["total_tokens"] == 30
    assert b1["count"] == 2 and b1["errors"] == 0 and b1["total_tokens"] == 6


def test_usage_grouping_is_scoped_to_the_requesting_user():
    info = _seed()
    # A non-admin (bob) sees only his own account / key, never alice's.
    users = _run(lambda s: analytics.usage_by_user(
        s, since=utcnow() - timedelta(hours=1), user_id=info["bob_id"], limit=1000))
    assert {r["username"] for r in users} == {info["bob"]}
    keys = _run(lambda s: analytics.usage_by_key(
        s, since=utcnow() - timedelta(hours=1), user_id=info["bob_id"], limit=1000))
    assert {r["key_name"] for r in keys} == {info["b1"]}


def _seed_owner() -> dict:
    """A non-admin server owner, a guest who uses that server, and traffic that isolates the
    ownership boundary.

    ``owner`` owns server S. Requests (all one unique model):
      R1 owner  on S       -> owner's own, on their server
      R2 guest  on S       -> lands on the owner's server (owner SHOULD see it)
      R3 guest  elsewhere  -> guest's own, not on the owner's server (owner must NOT see it)
      R4 owner  elsewhere  -> owner's own, on no owned server (still visible to owner)
    """
    tag = uuid.uuid4().hex[:10]
    owner, guest = f"owner-{tag}", f"guest-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            u_o = User(username=owner, password_hash=hash_password("passw0rd123"), is_admin=False)
            u_g = User(username=guest, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add_all([u_o, u_g])
            await session.commit()
            await session.refresh(u_o)
            await session.refresh(u_g)

            srv = Server(owner_id=u_o.id, name=f"owned-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            def mk_key(user_id: int, name: str) -> ClientKey:
                return ClientKey(user_id=user_id, name=name, key_hash=hash_token(generate_client_key()),
                                 key_prefix="sk-lr-own")

            k_o, k_g = mk_key(u_o.id, f"owner-key-{tag}"), mk_key(u_g.id, f"guest-key-{tag}")
            session.add_all([k_o, k_g])
            await session.commit()
            await session.refresh(k_o)
            await session.refresh(k_g)

            model = f"own-{tag}"

            def log(user_id, key_id, server_id, ptok, ctok, client_ip=None) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=user_id, key_id=key_id, server_id=server_id, status=200,
                    latency_ms=100, prompt_tokens=ptok, completion_tokens=ctok,
                    client_ip=client_ip,
                )

            session.add_all([
                log(u_o.id, k_o.id, srv.id, 10, 5),     # R1 owner on S
                # R2 guest on S (owner sees); its source address is the owner's to know
                log(u_g.id, k_g.id, srv.id, 100, 200, client_ip="203.0.113.7"),
                log(u_g.id, k_g.id, None, 7, 7),        # R3 guest elsewhere (owner must not see)
                log(u_o.id, k_o.id, None, 1, 1),        # R4 owner elsewhere (owner sees own)
            ])
            await session.commit()
            info.update(
                owner=owner, guest=guest, model=model, owner_id=u_o.id, guest_id=u_g.id,
                owner_key=k_o.name, guest_key=k_g.name,
            )

    asyncio.run(_go())
    return info


def test_server_owner_sees_all_traffic_on_their_servers():
    info = _seed_owner()
    since = utcnow() - timedelta(hours=1)

    # The owner sees their own requests (R1+R4) plus the guest's request that landed on their
    # server (R2) — but NOT the guest's traffic on servers they don't own (R3). #206: the guest's
    # contribution arrives as one masked bucket, so the owner keeps the load figure and never
    # learns the account or the key label behind it.
    users = _run(lambda s: analytics.usage_by_user(s, since=since, user_id=info["owner_id"], limit=1000))
    assert {r["username"] for r in users} == {info["owner"], analytics.OTHER_USER}
    own = next(r for r in users if not r["masked"])
    assert own["user_id"] == info["owner_id"] and own["account_count"] == 1
    assert own["count"] == 2 and own["total_tokens"] == 17                    # R1(15) + R4(2)
    other = next(r for r in users if r["masked"])
    assert other["user_id"] is None and other["account_count"] == 1
    assert other["count"] == 1 and other["total_tokens"] == 300               # R2 only
    assert info["guest"] not in {r["username"] for r in users}

    keys = _run(lambda s: analytics.usage_by_key(s, since=since, user_id=info["owner_id"], limit=1000))
    assert {r["key_name"] for r in keys} == {info["owner_key"], analytics.OTHER_KEY}
    own_key = next(r for r in keys if not r["masked"])
    assert own_key["key_id"] is not None and own_key["key_count"] == 1
    masked_key = next(r for r in keys if r["masked"])
    assert masked_key["key_id"] is None and masked_key["key_count"] == 1
    assert masked_key["count"] == 1  # only the request that hit the owner's server
    assert info["guest_key"] not in {r["key_name"] for r in keys}

    # Direction is one-way: the guest (who owns nothing) sees only their own two requests,
    # never the owner's.
    g_users = _run(lambda s: analytics.usage_by_user(s, since=since, user_id=info["guest_id"], limit=1000))
    assert {r["username"] for r in g_users} == {info["guest"]}
    assert next(r for r in g_users if r["username"] == info["guest"])["count"] == 2  # R2 + R3

    # The per-request log widens the same way: the owner's log includes the guest's row on their
    # server (R2) but not the guest's row elsewhere (R3) — and that row carries no identity (#206).
    rows = _run(lambda s: analytics.recent_requests(s, since=since, user_id=info["owner_id"], limit=1000))
    mine = [r for r in rows if r["model"] == info["model"]]
    assert len(mine) == 3  # R1, R2, R4
    foreign = [r for r in mine if r["masked"]]
    assert len(foreign) == 1  # only R2
    assert foreign[0]["username"] == analytics.OTHER_USER
    assert foreign[0]["key_name"] == analytics.OTHER_KEY
    assert foreign[0]["key_id"] is None  # not linkable back to the guest's key
    assert foreign[0]["client_ip"] is not None  # a masked row is still diagnosable as a source
    assert sum(1 for r in mine if r["username"] == info["guest"]) == 0


def _seed_abandonments() -> dict:
    """One server, one real fault, and the two rows that say the **caller** left (#322).

    All one account's rows in one window, scoped to that account so no other test's rows join:
      served 200 · `upstream_5xx` 500 · `client_cancelled` 499 attributed to the server,
      carrying the 120 s it spent answering a client that had already timed out (#321's shape) ·
      `client_cancelled` 499 on a null server (#169's queued cancellation).

    Faults are therefore 1 and refusals 1; the failed count is 3.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"abandon-owner-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            u = User(username=owner, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add(u)
            await session.commit()
            await session.refresh(u)
            owner_id = u.id
            assert owner_id is not None

            srv = Server(owner_id=owner_id, name=f"abandon-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"abandon-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-ab")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"abandon-{tag}"

            def log(status: int, error_class: str | None, server_id: int | None,
                    latency_ms: int | None) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=owner_id, key_id=key.id, server_id=server_id, status=status,
                    latency_ms=latency_ms, error_class=error_class,
                )

            session.add_all([
                log(200, None, srv.id, 100),
                log(500, "upstream_5xx", srv.id, 90),
                # #322: an engine really was asked and really spent the time, so the row keeps
                # its server and its duration — that duration is the capacity the caller cost.
                log(499, CLIENT_CANCELLED, srv.id, 120_000),
                # #169: nothing was dialled, so the row names no machine and has no engine time.
                log(499, CLIENT_CANCELLED, None, None),
            ])
            await session.commit()
            info.update(server_id=srv.id, key_name=key.name, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_a_caller_that_hung_up_is_not_that_servers_fault():
    """#322 (#321's ledger half): `client_cancelled` leaves `errors` in every view and stays
    in #125's failed count.

    A dispatched attempt its caller abandoned is attributed to the server that was working and
    carries that machine's seconds — which is precisely why it must not sit in the error column
    beside the engine's own 5xx: the operator's question there is "is this box failing?", and a
    client closing its socket does not answer it. #169's queued cancellation is the same class
    with no server. Both stay on the Requests page and in the error-class listing, because those
    answer "what ended badly".
    """
    info = _seed_abandonments()
    assert analytics._is_caller_gone(CLIENT_CANCELLED) is True
    assert analytics._is_fault(499, CLIENT_CANCELLED) is False, (
        "the Python-side twin must agree with `_faults`, or the in-memory aggregates disagree")
    assert analytics._is_fault(499, "upstream_5xx") is True

    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    s = _run(lambda db: analytics.summary(db, since=since, user_id=uid))
    assert s["total"] == 4 and s["errors"] == 1 and s["unsupported"] == 0, s
    assert s["refusals"] == 1, "#169's queued cancellation is still a refusal (#133 shape)"
    assert s["error_rate"] == 0.25, "one fault over four rows: neither cancellation moves it"

    servers = _run(lambda db: analytics.usage_by_server(db, since=since, user_id=uid, limit=1000))
    row = next(r for r in servers if r["server_id"] == info["server_id"])
    assert (row["count"], row["errors"], row["unsupported"]) == (3, 1, 0), row

    fleet = _run(lambda db: analytics.routing_report(db, since=since, user_id=uid))
    assert fleet["errors"] == 1 and fleet["error_rate"] == 0.25, fleet

    per_server = _run(lambda db: analytics.routing_by_server(db, since=since, user_id=uid,
                                                             limit=1000))
    r = next(x for x in per_server if x["server_id"] == info["server_id"])
    # The abandoned attempt is a request on that server and not a served one, and it is still
    # not an error: its seconds are the finding (#321), its status is not the server's fault.
    assert (r["requests"], r["served"], r["errors"], r["error_rate"]) == (3, 1, 1, 0.333), r

    classes = _run(lambda db: analytics.errors_by_class(db, since=since, user_id=uid))
    cancel = next(c for c in classes if c["error_class"] == CLIENT_CANCELLED)
    assert cancel["count"] == 2 and cancel["statuses"] == "499", classes


# --------------------------------------------------------------------------- #234: gaps are not faults
def _seed_faults_and_gaps() -> dict:
    """One server whose rows separate the two kinds of failed attempt (#234).

    All one account's rows on one server it owns, all in the window (scoped to that account, so no
    other test's rows join in):
      served 200 · `upstream_5xx` 500 · `upstream_4xx` 400 · `unsupported_endpoint` 404 ·
      `unsupported_error_body` 200 (#231) · plus one out-of-queue refusal on a null server (#133).

    Faults are therefore 3 (5xx, 4xx, refusal) and route gaps 2 — and the per-server view sees
    faults 2 and gaps 2, because a refusal belongs to the router rather than to an engine.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"gap-owner-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            u = User(username=owner, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add(u)
            await session.commit()
            await session.refresh(u)
            owner_id = u.id
            assert owner_id is not None

            srv = Server(owner_id=owner_id, name=f"gap-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"gap-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-gap")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"gap-{tag}"

            def log(status: int, error_class: str | None, server_id: int | None) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=owner_id, key_id=key.id, server_id=server_id, status=status,
                    latency_ms=100, error_class=error_class,
                )

            session.add_all([
                log(200, None, srv.id),
                log(500, "upstream_5xx", srv.id),
                log(400, "upstream_4xx", srv.id),   # §7: an engine's rejection stays a fault
                log(404, "unsupported_endpoint", srv.id),
                log(200, "unsupported_error_body", srv.id),
                log(503, "queue_full", None),
            ])
            await session.commit()
            info.update(server_id=srv.id, key_name=key.name, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_faults_and_route_gaps_split_in_every_aggregate():
    """#234: `errors` answers "is this failing?", `unsupported` answers "does the route exist?".

    One seeding, every view: the split has to hold in the totals, the timeline, both account-grouped
    views and both per-server routing views, or the pages and the REST contract disagree about which
    kind of failed attempt a number is.
    """
    info = _seed_faults_and_gaps()
    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    s = _run(lambda db: analytics.summary(db, since=since, user_id=uid))
    assert s["total"] == 6 and s["errors"] == 3 and s["unsupported"] == 2
    assert s["refusals"] == 1  # still inside `errors`: a refusal is the router's own failure (#133)
    assert s["error_rate"] == 0.5  # faults over all rows; the two gaps do not move it

    buckets = _run(lambda db: analytics.usage_over_time(db, since=since, user_id=uid))
    assert sum(b["count"] for b in buckets) == 6
    assert sum(b["errors"] for b in buckets) == 3
    assert sum(b["unsupported"] for b in buckets) == 2

    servers = _run(lambda db: analytics.usage_by_server(db, since=since, user_id=uid, limit=1000))
    row = next(r for r in servers if r["server_id"] == info["server_id"])
    assert row["count"] == 5 and row["errors"] == 2 and row["unsupported"] == 2

    users = _run(lambda db: analytics.usage_by_user(db, since=since, user_id=uid, limit=1000))
    mine = next(r for r in users if r["user_id"] == uid)
    assert mine["count"] == 6 and mine["errors"] == 3 and mine["unsupported"] == 2

    keys = _run(lambda db: analytics.usage_by_key(db, since=since, user_id=uid, limit=1000))
    mine_key = next(r for r in keys if r["key_name"] == info["key_name"])
    assert mine_key["count"] == 6 and mine_key["errors"] == 3 and mine_key["unsupported"] == 2

    fleet = _run(lambda db: analytics.routing_report(db, since=since, user_id=uid))
    assert fleet["errors"] == 3 and fleet["unsupported"] == 2 and fleet["error_rate"] == 0.5
    per_server = _run(lambda db: analytics.routing_by_server(db, since=since, user_id=uid,
                                                             limit=1000))
    r = next(x for x in per_server if x["server_id"] == info["server_id"])
    # Served is 2 rather than 1: #231's lied-200 attempt carries the engine's real success status, so
    # it is a served dispatch by status even though the router read it as a gap (#234 counts it as a
    # gap in `unsupported`, and never in `errors`).
    assert (r["requests"], r["served"], r["errors"], r["unsupported"], r["error_rate"]) == (
        5, 2, 2, 2, 0.4,
    )


def test_route_gaps_are_still_listed_as_failed_attempts_by_class():
    """The bound on #234: excluding the gap classes from `errors` does not hide the rows (#125).

    `errors_by_class` is the "what failed and why" view, and a gap really is a failed attempt, so it
    stays there with its own class — that is what makes the split a vocabulary change rather than a
    loss of information.
    """
    info = _seed_faults_and_gaps()
    rows = _run(lambda db: analytics.errors_by_class(
        db, since=utcnow() - timedelta(hours=1), user_id=info["owner_id"]))
    by_class = {r["error_class"]: r for r in rows}
    assert by_class["unsupported_endpoint"]["count"] == 1
    assert by_class["unsupported_error_body"]["count"] == 1
    assert by_class["upstream_4xx"]["count"] == 1
    assert by_class["queue_full"]["count"] == 1


# --------------------------------------------------------------------------- SSR + REST surfaces
def test_analytics_page_renders_by_user_and_by_key_sections():
    _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/analytics?window=1")
        assert page.status_code == 200
        assert "By user" in page.text
        assert "By API key" in page.text


def test_analytics_rest_users_and_keys():
    info = _seed()
    with TestClient(app) as c:
        _login(c)

        users = c.get("/admin/api/v1/analytics/users?window=1&limit=200")
        assert users.status_code == 200
        body = users.json()
        assert {info["alice"], info["bob"]} <= {r["username"] for r in body}
        assert all({"count", "errors", "prompt_tokens", "completion_tokens", "total_tokens"} <= set(r) for r in body)

        keys = c.get("/admin/api/v1/analytics/keys?window=1&limit=200")
        assert keys.status_code == 200
        kbody = keys.json()
        assert {info["a1"], info["a2"], info["b1"]} <= {r["key_name"] for r in kbody}
