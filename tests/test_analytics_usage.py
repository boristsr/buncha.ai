"""Analytics grouped by user and by API key (#30): requests + tokens per account and per key,
verified against seeded RequestLog rows and the SSR / REST surfaces."""
from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi.testclient import TestClient
from sqlalchemy import and_
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.digest import digest_text
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    CLIENT_CANCELLED,
    PREWARM_LOAD,
    QUEUE_BOUND_FLEET,
    QUEUE_BOUND_PER_KEY,
    QUEUE_FULL_CLASS,
    ROUTER_ESTIMATE,
    UPSTREAM_TIMEOUT,
    ClientKey,
    ConnectMode,
    RequestLog,
    Server,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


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
                a1=k_a1.name, a2=k_a2.name, b1=k_b1.name, model=model,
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


def test_usage_by_key_names_the_account_that_owns_each_key():
    """#679: an admin reading the by-key table should not have to cross-reference.

    Every row carries the username of the account its key belongs to, so the analytics page can
    print "who, then which key" the way the request log already does.
    """
    info = _seed()
    rows = _run(lambda s: analytics.usage_by_key(s, since=utcnow() - timedelta(hours=1), limit=1000))
    a1 = next((r for r in rows if r["key_name"] == info["a1"]), None)
    b1 = next((r for r in rows if r["key_name"] == info["b1"]), None)
    assert a1 and b1
    assert a1["username"] == info["alice"] and a1["user_id"] == info["alice_id"]
    assert b1["username"] == info["bob"] and b1["user_id"] == info["bob_id"]


def test_usage_by_key_keeps_a_foreign_account_unnamed():
    """#679 rides #206: a key row the viewer does not own says "another user", never the name.

    A server owner sees the guest's key bucket (the load is theirs), and the username column on
    that row must be masked exactly like the key label beside it — the request log's `_request_row`
    already does this per row; the by-key aggregate must not be the surface that leaks it.
    """
    info = _seed_owner()
    rows = _run(lambda s: analytics.usage_by_key(
        s, since=utcnow() - timedelta(hours=1), user_id=info["owner_id"], limit=1000))
    own = next(r for r in rows if not r["masked"])
    masked = next(r for r in rows if r["masked"])
    assert own["username"] == info["owner"] and own["user_id"] == info["owner_id"]
    assert masked["username"] == analytics.OTHER_USER and masked["user_id"] is None
    assert info["guest"] not in {r["username"] for r in rows}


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


# --------------------------------------------------------------------------- #432: a wait is not a fault
def _seed_patience() -> dict:
    """One machine with four attempts on it, of which two are its own fault.

    All one account's rows, on one server it owns, all inside the window:
      served 200 · `upstream_5xx` 500 · `transport_error` 0 · `upstream_timeout` 0

    Faults are 2 — the engine that answered 5xx and the engine nobody could reach — and the fourth row
    is the one this ticket is about: a tunneled request whose head never arrived. It is a failed attempt
    the operator has to be able to find, and it is not something the machine did.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"patience-owner-{tag}"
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

            srv = Server(owner_id=owner_id, name=f"patience-{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"patience-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-pat")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"patience-{tag}"

            def log(status: int, error_class: str | None, latency_ms: int | None) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=owner_id, key_id=key.id, server_id=srv.id, status=status,
                    latency_ms=latency_ms, error_class=error_class,
                )

            session.add_all([
                log(200, None, 900),
                log(500, "upstream_5xx", 60),
                log(0, "transport_error", 40),        # the engine could not be reached at all
                log(0, UPSTREAM_TIMEOUT, 300_000),    # the engine was asked, and had not answered yet
            ])
            await session.commit()
            info.update(server_id=srv.id, key_name=key.name, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_a_wait_that_ran_out_is_listed_and_charges_nothing_to_the_machine():
    """#432: `upstream_timeout` is a failed attempt the reader must see, on a server that is not failing.

    The ruling has two halves and they pull in opposite directions, which is why both are asserted on
    the same seeding. The row stays in #125's failed set — the errors-by-class table and the Requests
    page answer "what ended badly", and an engine that spent five minutes composing an answer it could
    not send is an answer worth finding. It leaves the fault set, which answers "is this box failing?":
    the same reason #234's route gaps and #322's abandonments are out, and a 300-second latency row
    beside a 40 ms transport failure in one error column is how a slow engine reads as a broken machine.
    """
    info = _seed_patience()
    assert analytics._is_engine_patience(UPSTREAM_TIMEOUT) is True
    assert analytics._is_fault(0, UPSTREAM_TIMEOUT) is False, (
        "the Python-side twin must agree with `_faults`, or the in-memory aggregates disagree")
    assert analytics._is_fault(0, "transport_error") is True, (
        "an engine nobody could reach is still the machine's fault: only the wait was ruled out")

    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    s = _run(lambda db: analytics.summary(db, since=since, user_id=uid))
    assert s["total"] == 4 and s["errors"] == 2 and s["unsupported"] == 0, s
    assert s["error_rate"] == 0.5, "two faults over four rows: the wait that ran out does not move it"

    servers = _run(lambda db: analytics.usage_by_server(db, since=since, user_id=uid, limit=1000))
    row = next(r for r in servers if r["server_id"] == info["server_id"])
    assert (row["count"], row["errors"], row["unsupported"]) == (4, 2, 0), row

    per_server = _run(lambda db: analytics.routing_by_server(db, since=since, user_id=uid,
                                                             limit=1000))
    r = next(x for x in per_server if x["server_id"] == info["server_id"])
    # Asked four times, failing twice, answered once. The wait is a request on the machine, and not an
    # error of it — and it is not a served request either (`served` is asserted in full, reader by
    # reader, in `test_the_word_served_means_one_thing_in_every_reader`, #614).
    assert (r["requests"], r["served"], r["errors"]) == (4, 1, 2), r

    classes = _run(lambda db: analytics.errors_by_class(db, since=since, user_id=uid))
    waited = next(c for c in classes if c["error_class"] == UPSTREAM_TIMEOUT), classes
    assert waited[0]["count"] == 1 and waited[0]["statuses"] == "0", waited
    assert next(c for c in classes if c["error_class"] == "transport_error")["count"] == 1, classes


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
    # Served is 1, not the 2 this assertion held before #614. #231's lied-200 attempt carries the engine's
    # real success status, which is why `status < 400` alone let it through — but the router read that body
    # as "no such route", failed the walk over, and never delivered that answer, so the attempt served
    # nothing. What the three counts now say is a partition of the five attempts on this machine: answered
    # 1, its own faults 2, route gaps 2 — where the loose spelling double-counted the gap row as both
    # served and unsupported.
    assert (r["requests"], r["served"], r["errors"], r["unsupported"], r["error_rate"]) == (
        5, 1, 2, 2, 0.4,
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
        # #679: the by-key rows carry the owner's username and id, so the page can name the
        # account beside the key without a second lookup.
        assert all("username" in r and "user_id" in r for r in kbody)


def test_analytics_by_key_table_names_the_user_before_the_key():
    """#679: the admin reads "who, then which key" on one row of the by-key table.

    The Requests page has carried a User column beside Key for years; the analytics by-key table
    did not, so an admin reading a busy key had to cross-reference. The account name now leads the
    row's identity, the key label follows, and the key id stays the muted suffix.
    """
    info = _seed()
    # The table shows the top 20 keys by request count, and the test database accumulates rows
    # across the file, so this test's two-request key would sit below the cut. Give it enough
    # traffic to top the table — the assertion is about the row's shape, not its rank.
    async def _boost() -> None:
        factory = get_session_factory()
        async with factory() as session:
            key = (await session.exec(
                select(ClientKey).where(ClientKey.name == info["a1"]))).first()
            session.add_all([
                RequestLog(
                    ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
                    user_id=info["alice_id"], key_id=key.id, status=200, latency_ms=10.0,
                )
                for _ in range(30)
            ])
            await session.commit()

    asyncio.run(_boost())
    with TestClient(app) as c:
        _login(c)
        page = c.get("/analytics?window=1").text
    i = page.index("<h2>By API key</h2>")
    segment = page[i:page.index("</table>", i)]
    assert "User" in segment and "API key" in segment
    # The username leads the key's identity on the row: name, then label, then muted id.
    row = segment[segment.index(info["a1"]) - 400:segment.index(info["a1"])]
    assert info["alice"] in row


def test_analytics_has_a_total_tokens_tile():
    """#1084 (amended by comment 30534): prompt + completion in one tile, compact like the
    dashboard's (#917), with the exact figure in the tooltip.

    The seed alone sums to 1,080 — under #917's million ceiling, where `ncompact` and `nsep`
    print identically, so it proves nothing about the amendment. The row added below puts Alice
    over the ceiling: the tile must read `1.1M` while the hover carries `1,080,000`.
    """
    info = _seed()

    async def _over_the_ceiling(session) -> None:
        key = (await session.exec(select(ClientKey).where(ClientKey.name == info["a1"]))).first()
        session.add(RequestLog(
            ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
            user_id=info["alice_id"], key_id=key.id, status=200, latency_ms=10.0,
            prompt_tokens=500_000, completion_tokens=578_920,
        ))
        await session.commit()

    _run(_over_the_ceiling)
    with TestClient(app) as c:
        _login_as(c, info["alice"])
        page = c.get("/analytics?window=24").text
    # Alice's rows: 160 + 500,000 prompt, 920 + 578,920 completion = 1,080,000.
    assert _tile(page, "Total tokens") == "1.1M", "the tile is not on the dashboard's compact filter"
    assert 'title="Total tokens: 1,080,000"' in page, "the hover lost the exact figure"
def test_analytics_tiles_compact_and_keep_the_full_figure_on_hover():
    """#1077: analytics tokens use the dashboard's compact format, with the exact figure in the title."""
    info = _seed()

    async def _add() -> None:
        factory = get_session_factory()
        async with factory() as session:
            key = (await session.exec(select(ClientKey).where(ClientKey.name == info["a1"]))).first()
            session.add(RequestLog(
                ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
                user_id=info["alice_id"], key_id=key.id, status=200, latency_ms=100.6,
                prompt_tokens=700_000_000, completion_tokens=0,
            ))
            await session.commit()

    asyncio.run(_add())
    with TestClient(app) as c:
        _login_as(c, info["alice"])
        page = c.get("/analytics?window=24").text
    # Alice has only her three fresh rows plus the 700M row: 160 + 700,000,000 prompt tokens.
    assert _tile(page, "Prompt tokens") == "700M"
    assert 'title="Full figure: 700,000,160 tokens"' in page
    assert _tile(page, "Avg latency (ms)") == "400"
    assert 'title="Full figure: 400.1 ms"' in page


# --------------------------------------------------------------------------- absolute period (#351)
# These rows live four and five days back, deliberately: every other test in this file writes its
# rows at `utcnow()`, so an admin-scoped read of a far period is only this fixture's traffic. A
# period that reaches "now" is therefore read through the owner's scope, which other tests' users
# and servers cannot enter.


def _stamp(value: datetime) -> str:
    """The shape a period bound arrives in: minute precision, no offset (`2026-11-05T13:00`)."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M")


def _tile(html: str, label: str) -> str:
    """The value printed beside a stat label, so a test can read a tile instead of grepping it."""
    found = re.search(
        rf'<span class="stat-value"[^>]*>([^<]*)</span><span class="stat-label">{re.escape(label)}</span>',
        html,
    )
    assert found, f"{label} tile missing from the served markup"
    return found.group(1)


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": "passw0rd123", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


_PERIOD_FIXTURE: dict | None = None


def _seed_period() -> dict:
    """Rows pinned to fixed UTC instants on two days, so a period can name exactly one of them.

    Seeded once and shared: every test here reads the same six rows, so a count is the same number
    on every page, and re-seeding per test would multiply each bucket by the number of tests that
    asked for it. The rows are never mutated, so sharing them costs nothing.

    The anchor is a whole hour four days back, and the first day is 26 h before that: a bucket
    boundary then lands on a whole hour, both days sit far from `utcnow()` so no other test's rows
    fall inside a period here, and both are well inside the ledger's 30 days.

      DAY_A-26h  model mA  owner  on S      200
      DAY_A      model mA  guest  on S      500 upstream_5xx  (the owner sees this, masked (#206))
      DAY_A      model mA  guest  elsewhere 200              (the owner must never see this)
      HOUR_B     model mB  owner  on S      200
      HOUR_B     model mB  owner  on S      200
      HOUR_B     model mB  guest  on S      404 unsupported_endpoint (a route gap, not a fault (#234))

    HOUR_B's hour therefore holds 3 attempts (0 faults, 1 gap) and DAY_A's hour holds 3 attempts
    (1 fault, 0 gaps).
    """
    global _PERIOD_FIXTURE
    if _PERIOD_FIXTURE is not None:
        # conftest's per-test cleanup tombstones every active server so fixed names never collide
        # (#148), which would leave this fixture's engine out of the fleet for the next test. Put it
        # back: the rows below still point at it, so the per-server table has a live server to show.
        async def _revive() -> None:
            factory = get_session_factory()
            async with factory() as session:
                srv = await session.get(Server, _PERIOD_FIXTURE["server_id"])
                if srv is not None and srv.deleted_at is not None:
                    srv.deleted_at = None
                    session.add(srv)
                    await session.commit()

        asyncio.run(_revive())
        return _PERIOD_FIXTURE

    tag = uuid.uuid4().hex[:10]
    owner, guest = f"powner-{tag}", f"pguest-{tag}"
    model_a, model_b = f"period-a-{tag}", f"period-b-{tag}"
    anchor = utcnow().replace(hour=3, minute=0, second=0, microsecond=0, tzinfo=UTC) \
        - timedelta(days=4)
    day_a = anchor - timedelta(hours=26)
    hour_b = anchor - timedelta(hours=2)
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

            srv = Server(owner_id=u_o.id, name=f"per-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            k_o = ClientKey(user_id=u_o.id, name=f"per-owner-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-per")
            k_g = ClientKey(user_id=u_g.id, name=f"per-guest-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-per")
            session.add_all([k_o, k_g])
            await session.commit()
            await session.refresh(k_o)
            await session.refresh(k_g)

            def log(ts, user_id, key_id, server_id, model, status, cls=None) -> RequestLog:
                return RequestLog(
                    ts=ts, model_requested=model, model_resolved=model, user_id=user_id,
                    key_id=key_id, server_id=server_id, status=status, error_class=cls,
                    latency_ms=100, ttft_ms=50, prompt_tokens=10, completion_tokens=20,
                )

            session.add_all([
                log(day_a, u_o.id, k_o.id, srv.id, model_a, 200),
                log(day_a, u_g.id, k_g.id, srv.id, model_a, 500, "upstream_5xx"),
                log(day_a, u_g.id, k_g.id, None, model_a, 200),
                log(hour_b, u_o.id, k_o.id, srv.id, model_b, 200),
                log(hour_b, u_o.id, k_o.id, srv.id, model_b, 200),
                log(hour_b, u_g.id, k_g.id, srv.id, model_b, 404, "unsupported_endpoint"),
            ])
            await session.commit()
            info.update(
                owner=owner, guest=guest, model_a=model_a, model_b=model_b, owner_id=u_o.id,
                server_id=srv.id, day_a=day_a, hour_b=hour_b,
            )

    asyncio.run(_go())
    _PERIOD_FIXTURE = info
    return info


def _bounds(start: datetime, end: datetime) -> str:
    """A `?from=&to=` pair, in the same encoding the page's own links use."""
    return urlencode({"from": _stamp(start), "to": _stamp(end)}, quote_via=quote, safe=":")


def test_analytics_reads_a_period_the_caller_names():
    """A named period is the half-open `[from, to)`: every read agrees, and rows outside are gone.

    #234's split is asserted alongside it on purpose — a period must keep the vocabulary a rolling
    window uses (faults apart from route gaps), not quietly re-bucket it.
    """
    info = _seed_period()
    day_a, hour_b = info["day_a"], info["hour_b"]
    hour = timedelta(hours=1)
    narrow = (hour_b - hour, hour_b + hour)
    wide = (day_a - hour, day_a + hour)

    stats_b = _run(lambda s: analytics.summary(s, since=narrow[0], until=narrow[1]))
    assert (stats_b["total"], stats_b["errors"], stats_b["unsupported"]) == (3, 0, 1)
    stats_a = _run(lambda s: analytics.summary(s, since=wide[0], until=wide[1]))
    assert (stats_a["total"], stats_a["errors"], stats_a["unsupported"]) == (3, 1, 0)

    # Every grouping reads the same range: the tables on one page cannot cover different periods.
    models = _run(lambda s: analytics.usage_by_model(
        s, since=narrow[0], until=narrow[1], limit=1000))
    assert {r["model"]: r["count"] for r in models if r["model"] == info["model_b"]} == {
        info["model_b"]: 3
    }
    keys = _run(lambda s: analytics.usage_by_key(
        s, since=narrow[0], until=narrow[1], limit=1000))
    assert sum(r["count"] for r in keys) == 3
    users = _run(lambda s: analytics.usage_by_user(
        s, since=wide[0], until=wide[1], limit=1000))
    assert sum(r["count"] for r in users) == 3
    fleet = _run(lambda s: analytics.routing_report(s, since=wide[0], until=wide[1]))
    assert fleet["requests"] == 3 and fleet["errors"] == 1 and fleet["unsupported"] == 0
    per_server = _run(lambda s: analytics.routing_by_server(
        s, since=narrow[0], until=narrow[1], limit=1000))
    row = next(x for x in per_server if x["server_id"] == info["server_id"])
    assert (row["requests"], row["errors"], row["unsupported"]) == (3, 0, 1)
    series = _run(lambda s: analytics.usage_over_time(
        s, since=narrow[0], until=narrow[1]))
    assert [b["bucket"] for b in series] == [hour_b] and series[0]["count"] == 3
    # The exclusive end is what keeps two adjacent periods from counting a boundary row twice: the
    # hour *before* the bucket is empty, and the bucket's own hour holds all three.
    before = _run(lambda s: analytics.usage_over_time(s, since=hour_b - hour, until=hour_b))
    assert before == []
    own = _run(lambda s: analytics.usage_over_time(s, since=hour_b, until=hour_b + hour))
    assert [b["bucket"] for b in own] == [hour_b] and own[0]["count"] == 3
    failed = _run(lambda s: analytics.errors_by_class(s, since=wide[0], until=wide[1]))
    assert {r["error_class"] for r in failed} == {"upstream_5xx"}
    listed = _run(lambda s: analytics.recent_requests(
        s, since=narrow[0], until=narrow[1], limit=100))
    assert len(listed) == 3 and {r["model"] for r in listed} == {info["model_b"]}


def test_analytics_bar_links_the_period_it_charts():
    """Clicking a bar asks this page the question the bar already answers (#351).

    A bar's href is the bucket it is drawn for, and re-reading the page over those bounds yields
    that bucket's own counts on every tile — chart and tables are then one measurement, not two.
    """
    info = _seed_period()
    hour = timedelta(hours=1)
    day_a, hour_b = info["day_a"], info["hour_b"]
    with TestClient(app) as c:
        _login(c)
        # 27 h of hourly bars: both seeded days, and nothing else in the ledger.
        page = c.get(f"/analytics?{_bounds(day_a - hour, hour_b + hour)}")
        assert page.status_code == 200
        hrefs = [
            html_lib.unescape(m)
            for m in re.findall(r'href="(/analytics\?from=[^"&]+&amp;to=[^"&]+)"', page.text)
        ]
        assert len(hrefs) == 2, "one bar per bucket, each linked to its own bounds"
        target = next(h for h in hrefs if f"from={_stamp(hour_b)}" in h)
        clicked = c.get(target)
        assert clicked.status_code == 200
        body = clicked.text
        assert (
            f"Period: <strong>{_stamp(hour_b).replace('T', ' ')} to "
            f"{_stamp(hour_b + hour).replace('T', ' ')} UTC</strong>" in body
        )
        assert _tile(body, "Requests") == "3"
        assert _tile(body, "Errors") == "0"
        assert _tile(body, "Unsupported routes") == "1"
        # Only that bucket's model survives the range, and the tile counts are the bar's height.
        assert info["model_b"] in body and info["model_a"] not in body
        # A period is carried into the request log rather than dropped for a rolling window.
        # Jinja escapes the query it is handed, so the served href carries `&amp;` between bounds.
        assert f"/requests?{_bounds(hour_b, hour_b + hour).replace('&', '&amp;')}" in body


def test_a_period_over_two_days_charts_one_bar_per_day():
    """Past two days hourly bars say nothing, so a bar becomes a day — and clicking it reads a day.

    #351's affordance is only honest while a bar can name its span, so the legend has to say which
    of the two the page is drawing.
    """
    info = _seed_period()
    with TestClient(app) as c:
        _login(c)
        hourly = c.get(f"/analytics?{_bounds(info['day_a'] - timedelta(hours=1), info['day_a'] + timedelta(hours=1))}").text
        assert "Each bar covers one hour" in hourly
        assert "req per hour" in hourly

        daily = c.get(f"/analytics?{_bounds(info['day_a'] - timedelta(hours=25), info['hour_b'] + timedelta(hours=1))}").text
        # The day bucket's own sentences. #915 retired the wording this guard first pinned — "Each bar
        # covers one 24 hours" — because the number was interpolated after the word "one", and the page
        # charts one unit or the other, so each branch now carries complete sentences: the unit sentence,
        # the peak's unit and the drill target all track the bucket the bars are drawn at.
        assert "Each bar covers one day" in daily
        assert "req per day" in daily
        assert "Each bar covers one hour" not in daily
        assert len(re.findall(r'href="/analytics\?from=', daily)) == 2, "one bar per day"
        # A day bar's link is a day long, which is how "see that day's stats" is asked.
        day_links = re.findall(r'href="(/analytics\?from=[^"&]+&amp;to=[^"&]+)"', daily)
        assert day_links and all("T00:00&" in html_lib.unescape(m) for m in day_links)


def test_a_period_the_page_cannot_honour_falls_back_and_says_so():
    """#229's rule for a filter: state the fallback, never answer a different question quietly.

    Each rejected range leaves the rolling window's own figures standing — the page does not guess
    at what the operator meant — and the note names the value it refused.
    """
    info = _seed_period()
    now = utcnow()
    bad = {
        "from=nonsense": "is not a UTC instant",
        _bounds(now - timedelta(hours=1), now - timedelta(hours=2)): "at or before",
        urlencode({"to": _stamp(now - timedelta(hours=1))}): "names an end without a start",
        _bounds(now - timedelta(days=40), now + timedelta(minutes=30)): "past the 30 days",
    }
    with TestClient(app) as c:
        _login(c)
        standing = c.get("/analytics?window=24").text
        for query, phrase in bad.items():
            page = c.get(f"/analytics?{query}")
            assert page.status_code == 200, query
            assert phrase in page.text, f"{query} did not say why it fell back"
            assert "showing the rolling window instead" in page.text
            # The window's figures still stand, and none of the fixture's far rows joined them.
            for label in ("Requests", "Errors", "Unsupported routes", "Error rate"):
                assert _tile(page.text, label) == _tile(standing, label), f"{query} changed the figures"
            assert "Period: <strong>" not in page.text
            assert info["model_a"] not in page.text and info["model_b"] not in page.text


def test_a_named_period_renames_the_window_statement():
    """A period has no hour count, so a statement that printed one would quote a number it missed.

    #204/#216's honesty rule is that a figure states the period it measured. #351 replaced the
    duration with the bounds in the tooltips and the prose that explains them; #487 then moved that
    prose out of the column headers and into one statement above the table, where a reader meets it
    before the numbers. So this checks the bounds appear where they now belong, and the hour count
    nowhere.
    """
    info = _seed_period()
    hour = timedelta(hours=1)
    bounds = f"{_stamp(info['hour_b'] - hour).replace('T', ' ')} to " \
             f"{_stamp(info['hour_b'] + hour).replace('T', ' ')} UTC"
    with TestClient(app) as c:
        # Read as the fixture's own server owner: the fleet table lists the servers that viewer
        # can see, which is this fixture's server regardless of what other suites deleted.
        _login_as(c, info["owner"])
        plain = c.get("/analytics?window=168").text
        assert ">Requests</th>" in plain and ">In / Out tok</th>" in plain
        assert "Every windowed column below covers the last <strong>168 h</strong>." in plain

        period = c.get(f"/analytics?{_bounds(info['hour_b'] - hour, info['hour_b'] + hour)}").text
        assert "(168 h)" not in period
        assert ">Requests</th>" in period
        assert bounds in period
        # The one statement, naming the bounds it was asked for rather than a duration it did not
        # measure — and still one statement, not a header each.
        assert (f"Every windowed column below covers <strong>{bounds}</strong> — an absolute range "
                "the page was asked for, not a rolling window.") in period
        # A tooltip that used to say "the last 24 h" now names the bounds it actually read.
        assert f"in {bounds}" in period


def test_a_period_survives_the_view_toggle_on_the_request_log():
    """The request log takes the period a bar named, and every link on it keeps asking for it.

    Its rows are the attempts that bar counted, so switching to Errors-only must not slip back to
    a rolling 24 h and list attempts the operator was not looking at.
    """
    info = _seed_period()
    hour = timedelta(hours=1)
    query = _bounds(info["hour_b"] - hour, info["hour_b"] + hour)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/requests?{query}")
        assert page.status_code == 200
        assert "Period: <strong>" in page.text and "Latest 100 attempts in it" in page.text
        assert info["model_b"] in page.text and info["model_a"] not in page.text
        # Both View links keep the range; only the escape hatch back to the rolling window does not.
        escaped = query.replace("&", "&amp;")
        assert f"/requests?{escaped}" in page.text
        assert f"/requests?{escaped}&errors_only=1" in page.text
        toggles = re.findall(r'href="/requests\?([^"]*errors_only=1)"', page.text)
        assert toggles and all("from=" in t and "to=" in t for t in toggles)
        errors_only = c.get(f"/requests?{query}&errors_only=1").text
        assert info["model_b"] in errors_only and info["model_a"] not in errors_only

        # With no period the window links stand, and the toggle uses them.
        plain = c.get("/requests?window=1").text
        assert "from=" not in plain
        assert "/requests?window=1&errors_only=1" in plain


def test_a_period_does_not_widen_a_server_owner_scope():
    """#206's boundary is about *who* may read a row, so an absolute period cannot move it.

    The owner reads a range that reaches now and still sees only their own requests plus the ones
    that ran on their server, with a stranger's account masked rather than named.
    """
    info = _seed_period()
    query = _bounds(info["day_a"] - timedelta(hours=1), utcnow() + timedelta(minutes=30))
    with TestClient(app) as c:
        _login_as(c, info["owner"])
        page = c.get(f"/analytics?{query}")
        assert page.status_code == 200
        # 5, not 6: the guest's request that ran on somebody else's engine is not the owner's to read.
        assert _tile(page.text, "Requests") == "5"
        assert _tile(page.text, "Errors") == "1"
        assert _tile(page.text, "Unsupported routes") == "1"
        assert info["guest"] not in page.text
        assert analytics.OTHER_USER in page.text
        assert "your requests and the" in page.text

        listed = c.get(f"/requests?{query}").text
        assert info["guest"] not in listed


def test_analytics_rest_takes_a_period_and_refuses_a_bad_one():
    """The REST surface answers 422 rather than falling back (#351).

    These endpoints are driven by programs that build a report on the answer, so a rejected range
    has to be a refusal the caller can see: quietly reading the whole fleet is how a report goes
    wrong without anybody noticing.
    """
    info = _seed_period()
    hour = timedelta(hours=1)
    day_a, hour_b = info["day_a"], info["hour_b"]
    narrow = _bounds(hour_b - hour, hour_b + hour)
    wide = _bounds(day_a - hour, day_a + hour)
    with TestClient(app) as c:
        _login(c)
        base = "/admin/api/v1/analytics"
        summary = c.get(f"{base}/summary?{narrow}").json()
        assert (summary["total"], summary["errors"], summary["unsupported"]) == (3, 0, 1)
        wide_summary = c.get(f"{base}/summary?{wide}").json()
        assert (wide_summary["total"], wide_summary["errors"]) == (3, 1)

        # `from` alone runs to now, so it reaches both days — read per model, not as a total,
        # because a range that ends now also contains every other fixture's traffic.
        since_only = c.get(f"{base}/models?from={_stamp(day_a - hour)}").json()
        counted = {m["model"]: m["count"] for m in since_only
                   if m["model"] in (info["model_a"], info["model_b"])}
        assert counted == {info["model_a"]: 3, info["model_b"]: 3}

        series = c.get(f"{base}/timeseries?{narrow}").json()
        assert [b["bucket"][:13] for b in series] == [f"{hour_b:%Y-%m-%dT%H}"]
        daily = c.get(
            f"{base}/timeseries?{_bounds(day_a - timedelta(hours=25), hour_b + hour)}"
        ).json()
        assert len(daily) == 2 and all(b["bucket"].endswith("T00:00:00Z") for b in daily)
        forced = c.get(f"{base}/timeseries?{narrow}&bucket_hours=3").json()
        assert len(forced) == 1

        servers = c.get(f"{base}/servers?{narrow}").json()
        assert sum(r["count"] for r in servers if r["server_id"] == info["server_id"]) == 3
        speed = c.get(f"{base}/speed?{narrow}").json()
        group = next(m for m in speed["models"] if m["model"] == info["model_b"])
        # 2 served attempts: the gap row is not served, so the group is still under the 3-sample gate.
        assert group["samples"] == 2 and group["decode_tps"] is None
        listed = c.get(f"{base}/requests?{wide}").json()
        assert len(listed) == 3 and {r["model"] for r in listed} == {info["model_a"]}

        refused = {
            "from=nonsense": "invalid period bound",
            _bounds(hour_b, hour_b): "must be after",
            urlencode({"to": _stamp(hour_b)}): "needs a 'from'",
            _bounds(utcnow() - timedelta(days=40), utcnow()): "more than 720 hours",
        }
        for query, phrase in refused.items():
            r = c.get(f"{base}/summary?{query}")
            assert r.status_code == 422, query
            assert phrase in r.json()["detail"], query


# --------------------------------------------------------------------------- #614: one word, one predicate
def _seed_served_shapes() -> dict:
    """One account, five client attempts, exactly one of which an engine answered.

    Five rows in one window, each a different thing a reader has to keep apart:

      `200` served · `upstream_5xx` 500 · `transport_error` 0 · `upstream_timeout` 0 ·
      `queue_full` 503 on a null server (#133) — plus one `prewarm_load` row at `200` (#334).

    The first four are #614's measured witness, all on one machine. The timings are chosen so a reader
    that got the word wrong cannot hide it: the served row's latency is 900 ms and the wait that ran out
    carries 300,000 ms, so the fingerprint of `status < 400` standing alone is a mean served latency of
    100,313 ms instead of 900 ms. The refusal row is here because `served` is not the same population as
    **got a slot** — four attempts queued and entered, one was answered. The pre-warm row is here because
    it is written with `status = 200`, so a loose predicate counts the router's own housekeeping as
    traffic it served. Every row carries a `queue_wait_ms` (the refusal at 0) so the digest's wait
    readers can be compared with each other rather than with an empty population.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"served-word-{tag}"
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

            srv = Server(owner_id=owner_id, name=f"served-word-{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"served-word-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-sw")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"served-word-{tag}"

            def log(status: int, error_class: str | None, server_id: int | None,
                    latency_ms: int | None, queue_wait_ms: int) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=owner_id, key_id=key.id, server_id=server_id, status=status,
                    latency_ms=latency_ms, error_class=error_class, queue_wait_ms=queue_wait_ms,
                    prompt_tokens=100, completion_tokens=20, warm_gate_ms=0,
                )

            session.add_all([
                log(200, None, srv.id, 900, 10),
                log(500, "upstream_5xx", srv.id, 60, 20),
                log(0, "transport_error", srv.id, 40, 30),
                log(0, UPSTREAM_TIMEOUT, srv.id, 300_000, 60),
                log(503, "queue_full", None, None, 0),
            ])
            # #334's own row: the router asked this machine, the load succeeded, and no client made it
            # happen. Its identity columns stay NULL exactly as `routing/prewarm.py` writes them, and it
            # is written with `status = 200` — which is the whole reason a loose `status < 400` is wrong
            # for the pre-warm's own demand reader.
            session.add(RequestLog(
                ts=utcnow(), model_requested=model, model_resolved=model, user_id=None,
                key_id=None, server_id=srv.id, status=200, latency_ms=1_500,
                error_class=PREWARM_LOAD, queue_wait_ms=0, warm_gate_ms=1_500,
                model_status="ready",
            ))
            await session.commit()
            info.update(server_id=srv.id, key_name=key.name, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_the_word_served_means_one_thing_in_every_reader():
    """#614: `served` is `status < 400` **and** no `error_class` — in the SQL flag, the digest, the
    in-memory readers, and the pre-warm's demand reader.

    The ticket was filed on a measured witness — `requests 4 · served 3 · errors 2` on a window where
    three of four attempts never got an answer — and the cause was that the module spelled the word four
    ways and two of them were `status < 400` alone. A failed engine attempt is written with `status = 0`,
    because 0 is this ledger's word for "nothing came back" rather than an HTTP code, and `0 < 400` is
    true. So one row read as **served** and as a **fault** at once, and `avg_latency_ms` — taken over
    served rows, while a status-0 row carries the whole attempt's wall time — put #432's 300-second wait
    in a machine's mean served latency.

    Every reader is asserted on one seeding, because the finding was a disagreement *between* readers,
    and a check on any one of them would have missed it.
    """
    info = _seed_served_shapes()
    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    # The Python twin, shape by shape.
    assert analytics._is_served(200, None) is True
    assert analytics._is_served(0, "transport_error") is False, "no answer in the row, so nothing was served"
    assert analytics._is_served(0, UPSTREAM_TIMEOUT) is False, "a wait that ran out is not an answer"
    assert analytics._is_served(500, "upstream_5xx") is False
    assert analytics._is_served(200, PREWARM_LOAD) is False, (
        "the router asked itself: #334's row is in no traffic figure, and served is a traffic figure")
    assert analytics._is_served(499, CLIENT_CANCELLED) is False, (
        "#322 put a caller that hung up outside both served and fault; `status < 400` alone read it in")

    # The SQL spelling the digest and the grouped views sum, and the pre-warm's derived one.
    sql = str(analytics._SERVED_ROWS.compile(compile_kwargs={"literal_binds": True}))
    assert "status < 400" in sql and "error_class IS NULL" in sql, sql
    demand = str(analytics._SERVED.compile(compile_kwargs={"literal_binds": True}))
    assert "error_class IS NULL" in demand, demand

    # Per-server: the witness. Four attempts on the machine, one answered, two faults, and the mean
    # served latency is the answered attempt's own 900 ms.
    per_server = _run(lambda db: analytics.routing_by_server(db, since=since, user_id=uid, limit=1000))
    r = next(x for x in per_server if x["server_id"] == info["server_id"])
    assert (r["requests"], r["served"], r["errors"]) == (4, 1, 2), r
    assert r["avg_latency_ms"] == 900.0, (
        "100,313 ms here is the fingerprint of the loose spelling: the 300 s wait averaged in as served")

    # Per-model groups the null-server refusal too, so its denominator is five, its served is still 1, and
    # its faults are three because a refusal is the router's own failure (#133) — the number a per-server
    # row cannot show, since the refusal named no machine.
    per_model = _run(lambda db: analytics.routing_by_model(db, since=since, user_id=uid, limit=1000))
    m = next(x for x in per_model if x["model"] == info["model"])
    assert (m["requests"], m["served"], m["errors"]) == (5, 1, 3), m

    # The digest's flags over the same rows. Its window excludes the router's own pre-warm (#334).
    digest = _run(lambda db: analytics.routing_digest(db, since=since, user_id=uid,
                                                      server_limit=100, model_limit=100))
    totals = digest["totals"]
    assert (totals["requests"], totals["served"], totals["failed"], totals["faults"]) == (5, 1, 4, 3), totals
    assert (totals["refusals"], totals["unsupported"]) == (1, 0), totals
    drow = next(x for x in digest["per_server"] if x["server_id"] == info["server_id"])
    assert (drow["requests"], drow["served"], drow["faults"]) == (4, 1, 2), drow
    dmodel = next(x for x in digest["per_model"] if x["model"] == info["model"])
    assert (dmodel["requests"], dmodel["served"], dmodel["faults"]) == (5, 1, 3), dmodel

    # Served is not "got a slot", and the digest names the slotted population without coining a third
    # word for it: every row, minus the ones the router answered with no server. Four client attempts
    # entered a queue; exactly one of them got an answer.
    buckets = digest["queue_wait"]["buckets"]
    assert sum(b["count"] for b in buckets) == 5, buckets
    assert sum(b["served"] for b in buckets) == 1, buckets
    assert sum(b["refused"] for b in buckets) == 1, buckets
    assert sum(b["count"] - b["refused"] for b in buckets) == 4, (
        "the slotted population #393 sizes its depth bounds against: it keeps the attempts that got in "
        "and then failed, which is exactly why it is not the served count")
    assert digest["queue_wait"]["all"]["rows"] == 5, digest["queue_wait"]
    assert digest["queue_wait"]["served"]["rows"] == 1, digest["queue_wait"]

    # The speed reader buckets rows in Python, so it is the one that needed the twin rather than the flag.
    speed = _run(lambda db: analytics.speed_report(db, since=since, user_id=uid, min_samples=1))
    group = next(x for x in speed["models"] if x["model"] == info["model"])
    assert group["samples"] == 1, (
        "four of these rows carry latency_ms and token counts; only one has an answer in it")

    # #334's demand reader: the router's own successful load must not earn its next load.
    used = _run(lambda db: analytics.most_used_models(db, since=since, limit=10_000))
    assert dict(used)[info["model"]] == 1, used


# --------------------------------------------------------------------------- #617: the router answering
def _seed_estimate_shape() -> dict:
    """One account, one machine, two `200`s — only one of which an engine answered.

    The served row is the witness's control: `200`, no class, the machine credited, 500 ms of real
    round trip, `model_status` ready. The other row is §9's token-count estimate exactly as
    `proxy/router.py::_record_estimate` writes it: `200`, no server, every token column NULL, and a
    `latency_ms` of 5 ms because counting characters locally is what that time measures.

    The timings are the fingerprint, as in #614's seeding: if the estimate reads as served, the speed
    reader's mean for this model falls from 500 ms toward 252 ms on the strength of a request no engine
    saw, and the per-model row reads `served 2` for one answer.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"estimate-{tag}"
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

            srv = Server(owner_id=owner_id, name=f"estimate-{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"estimate-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-es")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"estimate-{tag}"
            session.add_all([
                RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model, user_id=owner_id,
                    key_id=key.id, server_id=srv.id, status=200, latency_ms=500, ttft_ms=120,
                    error_class=None, queue_wait_ms=10, warm_gate_ms=0, prompt_tokens=100,
                    completion_tokens=20, model_status="ready", auth_source="key",
                ),
                # Written exactly as `_record_estimate` writes it, down to the queue wait it carries
                # from the attempts that failed before the estimate answered.
                RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model, user_id=owner_id,
                    key_id=key.id, server_id=None, status=200, latency_ms=5, ttft_ms=None,
                    error_class=ROUTER_ESTIMATE, queue_wait_ms=12, warm_gate_ms=None,
                    prompt_tokens=None, completion_tokens=None, cached_tokens=None,
                    auth_source="key",
                ),
            ])
            await session.commit()
            info.update(server_id=srv.id, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_a_router_estimate_row_is_not_served_and_not_a_fault():
    """#617: §9's estimate gets `error_class = router_estimate`, so it stops being a served request.

    Before the class it was the one row satisfying #614's `status < 400` **and** no class with no engine
    behind it, which made the same report disagree with itself: the digest's fleet `served` counted a
    router-side answer, and the per-machine half could not, by exactly the estimate count. The ruling is
    the repo's pattern for a row that is neither a success nor a fault — #334's `prewarm_load`, #231's
    `unsupported_error_body` — and this test is the fingerprint that the class does that job.

    Two things it must *not* do, each asserted because the ticket's rejected options reached for them.
    It is not `ROUTER_OWNED_CLASSES`: a pre-warm has no client, so #334 takes it out of every traffic
    aggregate, whereas this row really is a request someone made and they were answered — so the row
    stays in the traffic counts, in `_failed`, and in the errors-by-class listing (with the class naming
    it a router estimate, not an error). And `served` is still `status < 400` **and** no class: option 1
    would have written `server_id IS NOT NULL` into the predicate and quietly decided the same question
    for every future router-answered success row.
    """
    info = _seed_estimate_shape()
    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    # The twins, then the SQL they must agree with.
    assert analytics._is_served(200, ROUTER_ESTIMATE) is False, (
        "the router answered this one, so no engine served it — which is the whole ruling")
    assert analytics._is_fault(200, ROUTER_ESTIMATE) is False, (
        "no machine did anything on this row, so it says nothing about whether one is failing (#234)")
    assert analytics._is_router_answer(ROUTER_ESTIMATE) is True
    assert analytics._is_router_owned(ROUTER_ESTIMATE) is False, (
        "#334's exclusion removes a row no client made from the traffic counts; this row stays in them")
    faults_sql = str(and_(*analytics._faults([])).compile(compile_kwargs={"literal_binds": True}))
    assert ROUTER_ESTIMATE in faults_sql, "the SQL predicate must exclude the row its twin excludes"

    per_model = _run(lambda db: analytics.routing_by_model(db, since=since, user_id=uid, limit=1000))
    m = next(x for x in per_model if x["model"] == info["model"])
    assert (m["requests"], m["served"], m["errors"]) == (2, 1, 0), (
        "2/2/0 is the unclassified estimate: both 200s served, and a fault the router committed itself")
    assert m["avg_latency_ms"] == 500.0, (
        f"252.5 here is the estimate's 5 ms local character count averaged into a machine's "
        f"served latency as an engine round trip: {m['avg_latency_ms']}")
    # The rates the ruling named: both denominators are served rows, so the estimate is in neither.
    assert m["warm_ready_rate"] == 1.0, m
    assert m["pin_hit_rate"] is None, m

    digest = _run(lambda db: analytics.routing_digest(db, since=since, user_id=uid,
                                                     server_limit=100, model_limit=100))
    totals = digest["totals"]
    assert (totals["requests"], totals["served"], totals["failed"], totals["faults"]) == (2, 1, 1, 0), (
        f"failed keeps the row (#617's accepted cost: it is listed and named), faults does not: {totals}")
    dmodel = next(x for x in digest["per_model"] if x["model"] == info["model"])
    assert (dmodel["requests"], dmodel["served"], dmodel["faults"]) == (2, 1, 0), dmodel
    dserver = next(x for x in digest["per_server"] if x["server_id"] == info["server_id"])
    assert (dserver["requests"], dserver["served"], dserver["faults"]) == (1, 1, 0), (
        "the fleet half and the machine half now agree by nothing: that agreement was the finding")

    # The estimate keeps its own bucket arithmetic honest rather than hidden: the histogram's `refused` is
    # this digest's word for "no server was involved", so `count - refused` is still the slotted
    # population — one of these two rows entered a machine, the other never could have. #831 (option A)
    # ruled that reading stays for this column, and reversed it for every figure that counts callers.
    buckets = digest["queue_wait"]["buckets"]
    assert sum(b["count"] for b in buckets) == 2, buckets
    assert sum(b["served"] for b in buckets) == 1, buckets
    assert sum(b["count"] - b["refused"] for b in buckets) == 1, buckets
    assert totals["refusals"] == 0, (
        "#831: nobody was turned away by a 200 the router wrote for itself, so the capacity heading does "
        f"not count it: {totals['refusals']}")
    assert digest["queue_wait"]["refused"]["rows"] == 0, (
        "the refused-wait figure is the same capacity population, not the histogram's column")
    dmodel = next(x for x in digest["per_model"] if x["model"] == info["model"])
    assert dmodel["refusals"] == 0, dmodel
    refusal_classes = [r["error_class"] for r in digest["refusals"]]
    assert ROUTER_ESTIMATE not in refusal_classes, (
        f"the REFUSALS block lists what refused a caller; this row answered one: {refusal_classes}")

    # The speed reader buckets rows in Python over served rows, so it is the reader that would have
    # rated a local character count as an engine's throughput.
    speed = _run(lambda db: analytics.speed_report(db, since=since, user_id=uid, min_samples=1))
    group = next(x for x in speed["models"] if x["model"] == info["model"])
    assert group["samples"] == 1, "the estimate's 5 ms is not an engine round trip to rate"

    # And the row is still listed: the errors-by-class view shows it, with the status the caller got.
    classes = _run(lambda db: analytics.errors_by_class(db, since=since, user_id=uid))
    est = next(x for x in classes if x["error_class"] == ROUTER_ESTIMATE)
    assert est["count"] == 1 and str(est["statuses"]) == "200", est


def _seed_refusal_split() -> dict:
    """Five rows for one name: one served, one refused by each of three rules, and one estimate.

    The shape #831 is about. `summary`'s headline, `refusals_by_model` and the digest's refusal figures all
    answer "how many callers were turned away", and the digest's wait buckets answer "how many rows named
    no machine" — the same `server_id IS NULL` column, two questions, and §9's estimate row is the only
    row in the ledger where they part company. So the seed is one row of each kind a real refusal leaves
    (`queue_full` at the fleet bound, `model_unavailable` for a name nothing advertises, and
    `client_cancelled`, which is null-server and a departure at once), plus the served control and the
    estimate. Three refusals, four null-server rows: the numbers that say which population is which.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"split-{tag}"
    model = f"split-{tag}"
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
            srv = Server(owner_id=u.id, name=f"split-srv-{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            key = ClientKey(user_id=u.id, name=f"split-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-sp")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            base = {"ts": utcnow(), "model_requested": model, "model_resolved": model,
                    "user_id": u.id, "key_id": key.id, "auth_source": "key"}
            session.add_all([
                RequestLog(**base, server_id=srv.id, status=200, latency_ms=500, ttft_ms=120,
                           error_class=None, queue_wait_ms=10, warm_gate_ms=0, prompt_tokens=100,
                           completion_tokens=20, model_status="ready", streamed=False),
                # §9's estimate, exactly as `_record_estimate` writes it: a 200 the caller won, no machine,
                # and a queue wait carried from the attempts that failed before it answered.
                RequestLog(**base, server_id=None, status=200, latency_ms=5, ttft_ms=None,
                           error_class=ROUTER_ESTIMATE, queue_wait_ms=12, warm_gate_ms=None,
                           streamed=False),
                RequestLog(**base, server_id=None, status=503, latency_ms=30, ttft_ms=None,
                           error_class=QUEUE_FULL_CLASS, queue_bound=QUEUE_BOUND_FLEET,
                           queue_wait_ms=0, streamed=True),
                RequestLog(**base, server_id=None, status=503, latency_ms=8, ttft_ms=None,
                           error_class="model_unavailable", queue_wait_ms=0, streamed=False),
                # #322's departure is a null-server row too, so it is a refusal by both spellings and a
                # fault by neither: it must not be dropped from the capacity count along with the estimate.
                RequestLog(**base, server_id=None, status=499, latency_ms=4_000, ttft_ms=None,
                           error_class=CLIENT_CANCELLED, queue_wait_ms=4_000, streamed=True),
            ])
            await session.commit()
            info.update(owner_id=u.id, server_id=srv.id, model=model, key_id=key.id)

    asyncio.run(_go())
    return info


def test_the_capacity_heading_and_the_null_server_column_are_two_predicates():
    """#831, ruled 2026-12-14 (option A): two predicates, each counted against its own seed.

    The old code had one expression — `server_id IS NULL` — answering both "was anyone turned away?" and
    "was a machine involved?". #617 made the second question visible as a row: §9's estimate is a 200 with
    no server, so the fleet's capacity figure counted a request the caller won, while the wait buckets
    needed exactly that row to stay for `count - refused` to be the slotted population.

    Three refusals and four null-server rows are the fingerprint. Everything named as a refusal counts
    three; the histogram's `refused` column counts four; `errors_by_class` still shows the estimate,
    because a caller really was answered and that listing is not a capacity figure.
    """
    info = _seed_refusal_split()
    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    # The two predicates, spelled once and read by everything else.
    assert analytics._ADMISSION_ROWS is not analytics._NULL_SERVER_ROWS
    admitted = str(and_(analytics._NULL_SERVER_ROWS,
                        analytics._NOT_ROUTER_ANSWER).compile(
                            compile_kwargs={"literal_binds": True}))
    assert ROUTER_ESTIMATE in admitted, (
        "the capacity predicate must name the class it drops, not drop a row by id")

    summary = _run(lambda db: analytics.summary(db, since=since, user_id=uid))
    assert summary["refusals"] == 3, (
        f"a 200 the router wrote for itself is not a caller turned away: {summary['refusals']}")
    assert summary["refusals_streamed"] == 2, "the SSE half of those three refusals"
    assert summary["total"] == 5, summary
    # #234's separation is untouched by this change, and is asserted so: of the four rows that were not
    # served, two are faults, the departure is a departure, and the estimate is neither.
    assert summary["errors"] == 2, summary

    by_model = _run(lambda db: analytics.refusals_by_model(db, since=since, user_id=uid, limit=50))
    assert sum(r["count"] for r in by_model) == 3, by_model
    classes = {r["error_class"] for r in by_model}
    assert classes == {QUEUE_FULL_CLASS, "model_unavailable", CLIENT_CANCELLED}, (
        f"the per-name capacity table lists refusals, and this row is not one: {classes}")

    digest = _run(lambda db: analytics.routing_digest(db, since=since, user_id=uid,
                                                      server_limit=100, model_limit=100))
    totals = digest["totals"]
    assert (totals["requests"], totals["served"], totals["refusals"]) == (5, 1, 3), totals
    # #322's departure keeps its double life: a departure and a refusal, since the row really is null-server
    # and the caller really was not served.
    assert totals["abandoned"] == 1, totals
    assert ROUTER_ESTIMATE not in [r["error_class"] for r in digest["refusals"]], digest["refusals"]
    assert digest["queue_bounds"]["fleet"] == 1, digest["queue_bounds"]
    dmodel = next(x for x in digest["per_model"] if x["model"] == info["model"])
    assert dmodel["refusals"] == 3, dmodel

    # The arithmetic half: every null-server row is subtracted, estimate included, so `count - refused`
    # stays the population of attempts that got a slot — here one, the served row.
    buckets = digest["queue_wait"]["buckets"]
    assert sum(b["count"] for b in buckets) == 5, buckets
    assert sum(b["refused"] for b in buckets) == 4, buckets
    assert sum(b["count"] - b["refused"] for b in buckets) == 1, buckets
    # And the wait figure beside those buckets is the capacity population, so the estimate's 12 ms does
    # not price a wait that bought a 200 as though it had bought a refusal.
    assert digest["queue_wait"]["refused"]["rows"] == 3, digest["queue_wait"]["refused"]
    assert digest["queue_wait"]["refused"]["max_ms"] == 4_000, digest["queue_wait"]["refused"]

    # What the split must not lose: the row is still a failed attempt and still listed by name.
    classes = _run(lambda db: analytics.errors_by_class(db, since=since, user_id=uid))
    est = next(x for x in classes if x["error_class"] == ROUTER_ESTIMATE)
    assert est["count"] == 1 and str(est["statuses"]) == "200", est


# --------------------------------------------------------------------------- #642: which bound refused
def _seed_depth_bounds() -> dict:
    """Five refusals of one class, three of them raised by two different rules.

    The population is deliberate: `fleet` once, `per_key` twice, a `queue_full` row whose router did not
    record the bound, a refusal of another class that must not enter the split at all, and one served row
    whose machine answered normally. Those five rows are what the digest has to sort into three figures —
    and the reason #642 exists: on #338's storm, 140,275 refusals from one throwaway key read in every
    aggregate exactly like a fleet at `queue_global_depth`, and the remedy they call for is nothing alike.
    """
    tag = uuid.uuid4().hex[:10]
    owner = f"bounds-{tag}"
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

            srv = Server(owner_id=owner_id, name=f"bounds-{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            key = ClientKey(user_id=owner_id, name=f"bounds-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-bd")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            model = f"bounds-{tag}"

            def _refusal(bound: str | None, *, error_class: str = QUEUE_FULL_CLASS) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=None, user_id=owner_id,
                    key_id=key.id, server_id=None, status=503, error_class=error_class,
                    queue_wait_ms=0, queue_bound=bound, auth_source="key",
                )

            session.add_all([
                _refusal(QUEUE_BOUND_FLEET),
                _refusal(QUEUE_BOUND_PER_KEY),
                _refusal(QUEUE_BOUND_PER_KEY),
                _refusal(None),                       # a router that did not record which
                _refusal(None, error_class="model_unavailable"),   # not a depth refusal at all
                RequestLog(ts=utcnow(), model_requested=model, model_resolved=model,
                           user_id=owner_id, key_id=key.id, server_id=srv.id, status=200,
                           latency_ms=500, queue_wait_ms=40, queue_bound=None, auth_source="key"),
            ])
            await session.commit()
            info.update(server_id=srv.id, model=model, owner_id=owner_id)

    asyncio.run(_go())
    return info


def test_the_digest_says_which_depth_bound_refused():
    """#642: one refusal class, two rules, and a digest that can no longer blend them.

    `refusals` counts `queue_full` as one line because #393 comment 13464 ruled both bounds to that class;
    the fix is not a second class but the split this section reads off `RequestLog.queue_bound`. A window
    that is one hammering credential must not be readable as a fleet out of slots, and `unrecorded` is its
    own figure rather than folded into either bound, because a row written before #642 recorded nothing
    and #66 forbids turning that into an answer (#338's whole fleet would otherwise be charged to the
    bound that happened to be first in the code).
    """
    info = _seed_depth_bounds()
    since = utcnow() - timedelta(hours=1)
    uid = info["owner_id"]

    digest = _run(lambda db: analytics.routing_digest(db, since=since, user_id=uid,
                                                     server_limit=100, model_limit=100))
    assert digest["queue_bounds"] == {"fleet": 1, "per_key": 2, "unrecorded": 1}, digest["queue_bounds"]
    # The split is inside the refusal population, not a new population: 5 null-server rows, 4 of them
    # `queue_full`, and the fifth (`model_unavailable`) names no bound and enters no figure here.
    assert digest["totals"]["refusals"] == 5, digest["totals"]
    qf = next(x for x in digest["refusals"] if x["error_class"] == QUEUE_FULL_CLASS)
    assert qf["count"] == 4, digest["refusals"]
    assert sum(digest["queue_bounds"].values()) == qf["count"], (
        "every queue_full row is in exactly one of the three figures, and none is dropped")

    # The operator's text: the split is worth nothing if it only reaches the JSON.
    text = digest_text(digest, period="in the last hour", switches={})
    assert "queue_full by bound" in text, text
    assert "fleet depth 1" in text and "this key's share 2" in text, text
    assert "not recorded 1" in text, text

    # The listing carries the same fact per row, unmasked: a rule is not an identity (#206).
    rows = _run(lambda db: analytics.recent_requests(db, since=since, user_id=uid, limit=50))
    bounds = [r["queue_bound"] for r in rows]
    assert bounds.count(QUEUE_BOUND_PER_KEY) == 2 and bounds.count(QUEUE_BOUND_FLEET) == 1, bounds
    served = next(r for r in rows if r["status"] == 200)
    assert served["queue_bound"] is None, (
        "a request admitted past both bounds was refused by neither (#66)")
