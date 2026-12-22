"""The leaderboard: four boards ranked on one selectable metric, and the per-account opt-out that
hides a user row, its servers and its keys from all of them together.

Three things these tests are about, and one they are not about. They are about (a) the opt-out
reaching every board through the account that owns the row being ranked, (b) the metric actually
changing the ranking rather than only the column that is highlighted, and (c) what the page *says*
about the rows that are not there (#651): the heading names the ranked accounts, and nothing on the
page hints that hiding happens. They are not about the aggregation arithmetic — that is
`test_analytics_usage.py`'s subject, and the leaderboard reads the same `RequestLog` columns those
tests pin down.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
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
    """Three accounts, one server each, and traffic sized so the metrics disagree on the order.

    The counts are chosen so that no two metrics agree on the ranking: `total_tokens` and
    `requests` both put **alice** first, `tokens_out` puts **carol** first. That is the whole point
    of the fixture — a test that only checked "the board has rows" would pass on a page whose metric
    select did nothing, and a test that only checked the default metric would pass on a page that
    ranked one way forever.

    alice: 9 req, 300 in / 10 out each -> 2700 prompt, 90 out  = 2790 total, 90 out  (leads total_tokens, requests)
    carol: 3 req, 100 in / 300 out each -> 300 prompt, 900 out = 1200 total, 900 out (leads tokens_out)
    bob:   2 req, 100 in / 250 out each -> 200 prompt, 500 out = 700 total, 500 out  (never leads)
    """
    tag = uuid.uuid4().hex[:10]
    names = {n: f"{n}-{tag}" for n in ("alice", "bob", "carol")}
    info: dict = {"names": names, "model": f"lb-{tag}"}

    async def _go() -> None:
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

            users: dict[str, User] = {}
            for short, username in names.items():
                u = User(username=username, password_hash=hash_password("passw0rd123"),
                         is_admin=False)
                session.add(u)
                users[short] = u
            await session.commit()
            for u in users.values():
                await session.refresh(u)

            servers: dict[str, Server] = {}
            keys: dict[str, ClientKey] = {}
            for short, u in users.items():
                srv = Server(owner_id=u.id, name=f"srv-{short}-{tag}",
                             connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1")
                session.add(srv)
                servers[short] = srv
                k = ClientKey(user_id=u.id, name=f"key-{short}-{tag}",
                              key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-lb")
                session.add(k)
                keys[short] = k
            await session.commit()
            for s in servers.values():
                await session.refresh(s)
            for k in keys.values():
                await session.refresh(k)

            def log(user_short: str, status: int, ptok: int, ctok: int) -> RequestLog:
                u, srv, k = users[user_short], servers[user_short], keys[user_short]
                return RequestLog(
                    ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
                    user_id=u.id, key_id=k.id, server_id=srv.id, status=status,
                    latency_ms=100, prompt_tokens=ptok, completion_tokens=ctok,
                )

            session.add_all([
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("alice", 200, 300, 10),
                log("carol", 200, 100, 300),
                log("carol", 200, 100, 300),
                log("carol", 200, 100, 300),
                log("bob", 200, 100, 250),
                log("bob", 200, 100, 250),
            ])
            await session.commit()
            info.update(
                ids={short: users[short].id for short in users},
                server_ids={short: servers[short].id for short in servers},
                key_ids={short: keys[short].id for short in keys},
            )

    asyncio.run(_go())
    return info


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def _set_opt_out(user_id: int, hidden: bool) -> None:
    async def _go(session) -> None:
        u = await session.get(User, user_id)
        assert u is not None
        u.hide_from_leaderboard = hidden
        session.add(u)
        await session.commit()

    _run(_go)


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": "passw0rd123", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _since():
    return utcnow() - timedelta(hours=1)


# --------------------------------------------------------------------------- metric selectivity
def test_users_board_ranks_on_the_metric_it_was_asked_for():
    """The metric changes the order, not only the highlighted column.

    `total_tokens` and `requests` put alice first (9 requests, 2790 tokens); `tokens_out` puts carol
    first (900 output tokens against alice's 90). A page whose metric select was decorative would
    rank alice first on all three.
    """
    info = _seed()
    since = _since()
    total = _run(lambda s: analytics.leaderboard_users(s, since=since, metric="total_tokens",
                                                       limit=10, model=info["model"]))
    out = _run(lambda s: analytics.leaderboard_users(s, since=since, metric="tokens_out", limit=10,
                                                    model=info["model"]))
    requests = _run(lambda s: analytics.leaderboard_users(s, since=since, metric="requests",
                                                          limit=10, model=info["model"]))

    assert total[0]["label"] == info["names"]["alice"], total
    assert total[0]["total_tokens"] == 2790 and total[0]["count"] == 9, total[0]
    assert out[0]["label"] == info["names"]["carol"], out
    assert out[0]["completion_tokens"] == 900, out[0]
    assert requests[0]["label"] == info["names"]["alice"], requests
    # The three orderings are not the same list, which is what makes the select worth having.
    assert [r["label"] for r in total] != [r["label"] for r in out], (total, out)
    # And the leader really does change: alice tops two of the three, carol the third.
    assert total[0]["label"] == requests[0]["label"] != out[0]["label"], (total, requests, out)


def test_unknown_metric_falls_back_rather_than_raising():
    """A stale link shows a board, not a 400 — and says which metric it fell back to.

    #229's rule is that a filter states what it fell back to instead of quietly answering a
    different question; `parse_leaderboard_metric` is the half that decides the fallback, and the
    page renders the note from the value it was given.
    """
    assert analytics.parse_leaderboard_metric(None) == analytics.DEFAULT_LEADERBOARD_METRIC
    assert analytics.parse_leaderboard_metric("") == analytics.DEFAULT_LEADERBOARD_METRIC
    assert analytics.parse_leaderboard_metric("nonsense") == analytics.DEFAULT_LEADERBOARD_METRIC
    assert analytics.parse_leaderboard_metric("tokens_out") == "tokens_out"
    assert analytics.parse_leaderboard_metric("total_tokens") == "total_tokens"
    assert analytics.parse_leaderboard_metric("requests") == "requests"


# --------------------------------------------------------------------------- the four boards
def test_every_board_ranks_its_own_thing():
    """One reader per board, each naming the thing the board is about."""
    info = _seed()
    since = _since()
    users = _run(lambda s: analytics.leaderboard_users(s, since=since, limit=10, model=info["model"]))
    servers = _run(lambda s: analytics.leaderboard_servers(s, since=since, limit=10, model=info["model"]))
    keys = _run(lambda s: analytics.leaderboard_keys(s, since=since, limit=10, model=info["model"]))
    models_board = _run(lambda s: analytics.leaderboard_models(s, since=since, limit=10, model=info["model"]))

    assert {r["label"] for r in users} == set(info["names"].values())
    assert {r["label"] for r in servers} == {
        f"srv-{short}-{info['model'].split('-')[-1]}" for short in ("alice", "bob", "carol")
    }
    assert {r["label"] for r in keys} == {
        f"key-{short}-{info['model'].split('-')[-1]}" for short in ("alice", "bob", "carol")
    }
    assert {r["label"] for r in models_board} == {info["model"]}
    # Every row carries the same shape, so a template reads one set of keys off all four.
    for row in users + servers + keys + models_board:
        assert set(row) == {"label", "label_id", "count", "prompt_tokens",
                            "completion_tokens", "total_tokens"}, row


def test_servers_board_excludes_refusals_and_keys_board_excludes_keyless_rows():
    """#133's rule on the server board, and the key board's own boundary.

    A null-server row is an out-of-queue refusal, not a machine's load, so it never enters the
    server board. A null-key row has no credential, so it is not on the key board at all rather
    than on it as an anonymous row — the board ranks credentials.
    """
    info = _seed()
    since = _since()

    async def _add_unattributed(session) -> None:
        # One refusal (no server) and one keyless request, both on the model the board reads.
        session.add(RequestLog(
            ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
            user_id=info["ids"]["alice"], status=503, latency_ms=0,
            prompt_tokens=999, completion_tokens=999,
        ))
        await session.commit()

    _run(_add_unattributed)
    servers = _run(lambda s: analytics.leaderboard_servers(s, since=since, limit=100, model=info["model"]))
    keys = _run(lambda s: analytics.leaderboard_keys(s, since=since, limit=100, model=info["model"]))

    # The refusal's 999/999 tokens are in nobody's server row.
    assert all(r["total_tokens"] != 1998 for r in servers), servers
    # 14 attributed requests (9 alice + 3 carol + 2 bob); the refusal has no server so it is out.
    assert sum(r["count"] for r in servers) == 14, servers
    # The keyless row is on no key's row either: the 14 attributed requests are all there is.
    assert sum(r["count"] for r in keys) == 14, keys


# --------------------------------------------------------------------------- the opt-out
def test_opt_out_hides_the_user_row_from_the_users_board():
    info = _seed()
    since = _since()
    _set_opt_out(info["ids"]["alice"], True)
    rows = _run(lambda s: analytics.leaderboard_users(s, since=since, limit=10, model=info["model"]))
    assert info["names"]["alice"] not in {r["label"] for r in rows}, rows
    assert info["names"]["bob"] in {r["label"] for r in rows}, rows


def test_opt_out_hides_their_servers_from_the_servers_board():
    """The server board reads the opt-out through the *owner*, not through the request.

    A server that served traffic for other accounts is still out: the flag says the account is off
    the boards, and a board that ranked its machine under a different label would answer a question
    nobody asked.
    """
    info = _seed()
    since = _since()
    _set_opt_out(info["ids"]["bob"], True)
    rows = _run(lambda s: analytics.leaderboard_servers(s, since=since, limit=10, model=info["model"]))
    assert f"srv-bob-{info['model'].split('-')[-1]}" not in {r["label"] for r in rows}, rows
    assert len(rows) == 2, rows


def test_opt_out_hides_their_keys_from_the_keys_board():
    info = _seed()
    since = _since()
    _set_opt_out(info["ids"]["carol"], True)
    rows = _run(lambda s: analytics.leaderboard_keys(s, since=since, limit=10, model=info["model"]))
    assert f"key-carol-{info['model'].split('-')[-1]}" not in {r["label"] for r in rows}, rows
    assert len(rows) == 2, rows


def test_opt_out_takes_their_requests_out_of_the_model_board():
    """The model board has no owner of its own, so the opt-out is applied to the rows.

    A model is shared fleet-wide, but the accounts that drove it have opted out and their requests
    are part of the figure — so their rows stop counting toward the model's total. That is the only
    reading under which "this model is the most used" stays true after the flag is set.
    """
    info = _seed()
    since = _since()
    before = _run(lambda s: analytics.leaderboard_models(s, since=since, limit=10, model=info["model"]))
    assert before[0]["count"] == 14 and before[0]["total_tokens"] == 4690, before

    _set_opt_out(info["ids"]["alice"], True)
    after = _run(lambda s: analytics.leaderboard_models(s, since=since, limit=10, model=info["model"]))
    assert after[0]["count"] == 5, after
    assert after[0]["total_tokens"] == 4690 - 2790, after


def test_opt_out_is_whole_account_not_per_board():
    """One flag, one meaning: all four boards lose the account at once.

    This is the test that would fail if a future change wired the opt-out into one board only — the
    shape of bug the requirement was written to prevent, because a server board still naming an
    opted-out owner's machine answers the question the flag was asked to avoid.
    """
    info = _seed()
    since = _since()
    _set_opt_out(info["ids"]["alice"], True)
    tag = info["model"].split("-")[-1]
    assert info["names"]["alice"] not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_users(s, since=since, limit=100, model=info["model"]))}
    assert f"srv-alice-{tag}" not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_servers(s, since=since, limit=100, model=info["model"]))}
    assert f"key-alice-{tag}" not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_keys(s, since=since, limit=100, model=info["model"]))}
    # And the model board loses their *traffic*, not a row: the model is still there, smaller.
    models_board = _run(lambda s: analytics.leaderboard_models(s, since=since, limit=100, model=info["model"]))
    assert models_board[0]["count"] == 5, models_board


def test_opting_back_in_returns_the_account_to_every_board():
    """The recovery is the same switch, and it is complete: no board keeps a stale exclusion."""
    info = _seed()
    since = _since()
    _set_opt_out(info["ids"]["alice"], True)
    assert info["names"]["alice"] not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_users(s, since=since, limit=100, model=info["model"]))
    }
    _set_opt_out(info["ids"]["alice"], False)
    rows = _run(lambda s: analytics.leaderboard_users(s, since=since, limit=100, model=info["model"]))
    assert info["names"]["alice"] in {r["label"] for r in rows}, rows


def test_visible_by_default():
    """An opt-in board would ship empty and read as broken, so the column defaults to visible."""
    assert models.User.model_fields["hide_from_leaderboard"].default is False


def test_a_tombstoned_account_is_off_every_board_even_without_the_flag():
    """An erasure excludes on its own; ``deactivate_user`` never sets the opt-out flag.

    ``cascade.deactivate_user`` stamps ``deleted_at``, anonymises the username and clears the
    credentials, but leaves ``hide_from_leaderboard`` alone — the row survives on purpose so
    ``RequestLog.user_id`` keeps its attribution. So a board that filtered only on the flag would
    rank an erased account under its tombstone name, which is the one outcome an erasure exists to
    prevent. The exclusion is therefore ``deleted_at`` *or* the flag, in SQL rather than in Python,
    so the ``LIMIT`` still cuts visible rows.
    """
    info = _seed()
    since = _since()
    tag = info["model"].split("-")[-1]
    _tombstone(info["ids"]["alice"])
    rows = _run(lambda s: analytics.leaderboard_users(s, since=since, limit=100, model=info["model"]))
    assert info["names"]["alice"] not in {r["label"] for r in rows}, rows
    assert f"srv-alice-{tag}" not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_servers(s, since=since, limit=100, model=info["model"]))
    }
    assert f"key-alice-{tag}" not in {
        r["label"] for r in _run(lambda s: analytics.leaderboard_keys(s, since=since, limit=100, model=info["model"]))
    }
    # And the model board loses their traffic, exactly as an opt-out does.
    models_board = _run(lambda s: analytics.leaderboard_models(s, since=since, limit=100, model=info["model"]))
    assert models_board[0]["count"] == 5, models_board


def _tombstone(user_id: int) -> None:
    """Stamp ``deleted_at`` the way ``cascade.deactivate_user`` does, without the rest of it.

    Written against the column rather than calling the cascade, so the test fails if the exclusion
    stops reading ``deleted_at`` and not if some unrelated part of erasure changes shape.
    """
    async def _go(session) -> None:
        u = await session.get(User, user_id)
        assert u is not None
        u.deleted_at = utcnow()
        session.add(u)
        await session.commit()

    _run(_go)

# --------------------------------------------------------------------------- the contributed board
def _seed_cross() -> dict:
    """#812's fixture: machines that serve for *other* accounts, and one door refusal.

    alice owns srv-a and sends nothing herself. carol's key sends two requests (100 in / 400 out
    each) to srv-a, one request (50 / 50) to her own srv-c, and one door refusal (500 in / 0 out,
    no server — #133's shape). bob owns srv-b and sends one request (1200 in / 0 out) to it.

    The boards must disagree on this fixture, because that is what #812's board is for:

    usage (`total_tokens`): carol 1600 (her refusals and her own rows all count — the users board
      has no server filter), bob 1200, alice absent, because she sent nothing.
    contributed (`total_tokens`): bob 1200, alice 1000 (carol's traffic on alice's machine),
      carol 100 (her own srv-c only; the refusal is not a machine's work).
    """
    tag = uuid.uuid4().hex[:10]
    names = {n: f"{n}-x-{tag}" for n in ("alice", "bob", "carol")}
    info: dict = {"names": names, "model": f"lbc-{tag}"}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            users: dict[str, User] = {}
            for short, username in names.items():
                u = User(username=username, password_hash=hash_password("passw0rd123"),
                         is_admin=False)
                session.add(u)
                users[short] = u
            await session.commit()
            for u in users.values():
                await session.refresh(u)

            servers: dict[str, Server] = {}
            keys: dict[str, ClientKey] = {}
            for short, u in users.items():
                srv = Server(owner_id=u.id, name=f"srvx-{short}-{tag}",
                             connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1")
                session.add(srv)
                servers[short] = srv
                k = ClientKey(user_id=u.id, name=f"keyx-{short}-{tag}",
                              key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-lb")
                session.add(k)
                keys[short] = k
            await session.commit()
            for s in servers.values():
                await session.refresh(s)
            for k in keys.values():
                await session.refresh(k)

            def log(requester: str, server: str | None,
                    status: int, ptok: int, ctok: int) -> RequestLog:
                u, k = users[requester], keys[requester]
                return RequestLog(
                    ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
                    user_id=u.id, key_id=k.id,
                    server_id=servers[server].id if server is not None else None,
                    status=status, latency_ms=100, prompt_tokens=ptok, completion_tokens=ctok,
                )

            session.add_all([
                log("carol", "alice", 200, 100, 400),
                log("carol", "alice", 200, 100, 400),
                log("carol", "carol", 200, 50, 50),
                log("carol", None, 503, 500, 0),
                log("bob", "bob", 200, 1200, 0),
            ])
            await session.commit()
            info.update(
                ids={short: users[short].id for short in users},
                server_ids={short: servers[short].id for short in servers},
                key_ids={short: keys[short].id for short in keys},
            )

    asyncio.run(_go())
    return info


def test_contributed_board_ranks_owners_of_what_their_machines_served():
    """#812: the board counts the machine's work, whoever held the key.

    carol's two requests on alice's server are alice's contribution and carol's usage, and the two
    boards must disagree on exactly that. alice ranks on contributed while sending nothing herself
    — the capacity a machine contributes is not the traffic its owner happens to send. And the door
    refusal (no server) is not a machine's work: it counts on the usage board, which has no server
    filter, and nowhere on this one.
    """
    info = _seed_cross()
    since = _since()
    total = _run(lambda s: analytics.leaderboard_users_contributed(
        s, since=since, metric="total_tokens", limit=10, model=info["model"]))
    out = _run(lambda s: analytics.leaderboard_users_contributed(
        s, since=since, metric="tokens_out", limit=10, model=info["model"]))

    assert [r["label"] for r in total] == [
        info["names"]["bob"], info["names"]["alice"], info["names"]["carol"]
    ], total
    assert total[1]["total_tokens"] == 1000 and total[1]["count"] == 2, total[1]
    # The metric still picks the ranking: alice's machine produced the output tokens.
    assert [r["label"] for r in out] == [
        info["names"]["alice"], info["names"]["carol"], info["names"]["bob"]
    ], out
    # And the usage board disagrees, which is the reason the board exists.
    usage = _run(lambda s: analytics.leaderboard_users(
        s, since=since, metric="total_tokens", limit=10, model=info["model"]))
    assert usage[0]["label"] == info["names"]["carol"], usage
    assert info["names"]["alice"] not in {r["label"] for r in usage}, usage


def test_opt_out_hides_the_owner_and_only_the_owner_on_the_contributed_board():
    """The flag hides an account's own row — the machine leaves even for traffic it served others.

    The other half is what does *not* happen: carol's opt-out removes carol's row (her srv-c), but
    the traffic her key sent to alice's machine still counts on alice's row. The flag hides the
    account's user row, its servers and its keys together (#812's ruling, the page's footer); it
    does not reach back out and subtract the account's traffic from someone else's machine.
    """
    info = _seed_cross()
    since = _since()
    _set_opt_out(info["ids"]["alice"], True)
    rows = _run(lambda s: analytics.leaderboard_users_contributed(
        s, since=since, limit=10, model=info["model"]))
    assert info["names"]["alice"] not in {r["label"] for r in rows}, rows
    assert info["names"]["bob"] in {r["label"] for r in rows}, rows

    _set_opt_out(info["ids"]["alice"], False)
    _set_opt_out(info["ids"]["carol"], True)
    rows = _run(lambda s: analytics.leaderboard_users_contributed(
        s, since=since, limit=10, model=info["model"]))
    assert info["names"]["carol"] not in {r["label"] for r in rows}, rows
    alice = next(r for r in rows if r["label"] == info["names"]["alice"])
    assert alice["total_tokens"] == 1000, (
        "carol's opt-out subtracted her traffic from the machine that served it; the flag hides "
        "carol's row, not the work alice's machine did")


# --------------------------------------------------------------------------- the page
def test_page_renders_the_board_and_the_metric_links():
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/leaderboard")
        assert r.status_code == 200, r.text
        body = r.text
        assert info["names"]["alice"] in body
        # Every board and every metric is offered as a link, so a bookmarked board is the board it
        # was clicked to.
        for board in ("users", "contributed", "servers", "keys", "models"):
            assert f"board={board}" in body, board
        for metric in ("total_tokens", "tokens_out", "requests"):
            assert f"metric={metric}" in body, metric


def test_page_ranks_on_the_metric_in_the_query():
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        default = client.get("/leaderboard")
        assert default.status_code == 200
        assert info["names"]["alice"] in default.text
        out = client.get("/leaderboard?metric=tokens_out")
        assert out.status_code == 200
        assert info["names"]["carol"] in out.text
        # The two orderings differ on the page, not only in the query layer.
        assert default.text.index(info["names"]["alice"]) < default.text.index(
            info["names"]["carol"]), "total_tokens must rank alice above carol"
        assert out.text.index(info["names"]["carol"]) < out.text.index(
            info["names"]["alice"]), "tokens_out must rank carol above alice"


def test_page_says_when_it_fell_back_off_an_unknown_metric():
    with TestClient(app) as client:
        _login(client)
        r = client.get("/leaderboard?metric=nonsense")
        assert r.status_code == 200
        assert "nonsense" in r.text, "a rejected metric is named rather than silently replaced"


def test_a_model_narrow_is_stated_and_carried_by_every_link():
    """`?model=` narrows the boards, says so on the page, and survives a click.

    Two halves, because each fails on its own. The page has to *name* the narrow — a board that
    silently showed one model's traffic under the un-narrowed heading would be lying about its range —
    and every link on the page has to carry it, or the first click on a window, board or metric would
    answer a wider question than the reader asked. The narrow is reached from a model's own row
    elsewhere, not typed here, so there is deliberately no control that sets it.
    """
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        fleet = client.get("/leaderboard")
        assert "model=" not in fleet.text, "an un-narrowed board carries no dangling model param"

        r = client.get(f"/leaderboard?model={info['model']}")
        assert r.status_code == 200, r.text
        assert info["model"] in r.text, "the narrow is named on the page"
        assert "Show all models" in r.text, "and there is a way back off it"
        # Every filter link on the page keeps it: window chips, boards and metrics.
        for frag in ("window=1", "board=servers", "metric=requests"):
            link = next(h for h in re.findall(r'href="[^"]*"', r.text) if frag in h)
            assert f"model={info['model']}" in link, f"{frag} dropped the narrow: {link}"


def test_page_names_the_population_it_ranks_and_says_nothing_about_hiding():
    """#651 (ruled 2026-12-13): the heading says *ranked accounts*, and no reader is told hiding exists.

    Two halves, and each fails on its own. The heading used to claim the fleet, which goes quietly
    false the first time an account opts out, so the board is labelled for the accounts it really
    ranks. The other half is what must *not* be here: the ruling rejected a neutral line saying
    opted-out accounts are not ranked, and a count of them, because either one tells a reader that
    hiding happens — information about the very accounts the opt-out exists to protect. The only
    opt-out sentence this page may carry is the flash an opted-out account reads about itself (the
    test below), and the control itself stays on Profile.
    """
    info = _seed()
    _set_opt_out(info["ids"]["carol"], True)
    with TestClient(app) as client:
        _login_as(client, info["names"]["alice"])
        r = client.get("/leaderboard")
        assert r.status_code == 200, r.text
        assert "Leaderboard of ranked accounts" in r.text, "the heading names the set it ranks"
        assert "fleet" not in r.text.lower(), "and claims nothing about the whole fleet"
        for hint in ("opt out", "opted out", "hidden from every board", "hide me"):
            assert hint not in r.text.lower(), f"the page hints that hiding happens: {hint}"
        body = r.text.split("<tbody>")[1].split("</tbody>")[0]
        assert info["names"]["carol"] not in body, "the opted-out account is not ranked"
        assert info["names"]["alice"] in body, "and a reader who stayed is still on the board"


def test_page_tells_an_opted_out_account_it_is_off_the_board():
    info = _seed()
    _set_opt_out(info["ids"]["alice"], True)
    with TestClient(app) as client:
        _login_as(client, info["names"]["alice"])
        r = client.get("/leaderboard")
        assert r.status_code == 200
        # Alice's username appears in the nav bar (she is signed in), but not as a ranked row.
        # Check the table body specifically, not the whole page.
        body = r.text.split("<tbody>")[1].split("</tbody>")[0] if "<tbody>" in r.text else ""
        assert info["names"]["alice"] not in body, "alice must not appear as a ranked row"
        assert "opted out" in r.text, "the account reads its own absence rather than guessing"


def test_profile_card_toggles_the_opt_out():
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/profile")
        assert r.status_code == 200
        assert "Hide me from the leaderboard" in r.text
        token = client.cookies.get("lr_csrf")
        post = client.post(
            "/profile/leaderboard",
            data={"csrf_token": token, "hide": "1"},
            follow_redirects=False,
        )
        assert post.status_code == 303, post.text
        u = _run(lambda s: s.get(User, info["ids"]["alice"]))
        assert u.hide_from_leaderboard is False  # alice was never touched by this post

        # Now tick it for the signed-in admin and read it back off the row.
        admin = _run(lambda s: s.exec(select(User).where(User.username == ADMIN_USER))).first()
        post = client.post(
            "/profile/leaderboard",
            data={"csrf_token": client.cookies.get("lr_csrf"), "hide": "1"},
            follow_redirects=False,
        )
        assert post.status_code == 303
        admin = _run(lambda s: s.get(User, admin.id))
        assert admin.hide_from_leaderboard is True

        # And untick it: an unticked checkbox posts nothing, so the field must mean "visible".
        post = client.post(
            "/profile/leaderboard",
            data={"csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert post.status_code == 303
        admin = _run(lambda s: s.get(User, admin.id))
        assert admin.hide_from_leaderboard is False


def test_page_offers_both_user_boards_by_their_new_names():
    """#812's rename: the bare "Users" tab becomes "Users by Usage", beside the new board.

    The rename exists to make room — once there are two ways to count accounts the bare word is
    ambiguous — so the old label must be gone, not merely joined.
    """
    _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/leaderboard")
        assert r.status_code == 200, r.text
        # Scoped to the board row: the nav bar carries its own "Users" link to the admin page,
        # which is a different thing and keeps its name.
        board_row = next(
            p for p in re.findall(r"<p[^>]*>.*?</p>", r.text, re.S) if "Board:" in p
        )
        assert "Users by Usage" in board_row
        assert "Users by Contributed" in board_row
        assert ">Users</a>" not in board_row, "the ambiguous bare label survives the rename"
        assert "board=contributed" in r.text


def test_page_renders_the_contributed_board_when_asked():
    info = _seed_cross()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/leaderboard?board=contributed")
        assert r.status_code == 200, r.text
        body = r.text.split("<tbody>")[1].split("</tbody>")[0]
        assert body.index(info["names"]["bob"]) < body.index(info["names"]["alice"]), (
            "bob's machine served more tokens than alice's")
        # The ranked thing is an account, so the column header says User — the board that ranks
        # owners does not borrow the model board's header.
        thead = r.text.split("<thead>")[1].split("</thead>")[0]
        assert "User" in thead and "Model" not in thead, thead
        # The board survives the window links: clicking 24h from here stays on the contributed board.
        link = next(h for h in re.findall(r'href="[^"]*"', r.text) if "window=24" in h)
        assert "board=contributed" in link, link


def test_anonymous_visitor_is_sent_to_login():
    with TestClient(app) as client:
        r = client.get("/leaderboard", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"


# --------------------------------------------------------------------------- the leaders graph (#990)
def _board_rows() -> list[dict]:
    """Three rows in the shape the board readers return, sized so the three metrics disagree.

    Same arithmetic as `_seed`, in plain dicts: `leaders_chart` is a presentation rule over rows the
    readers have already aggregated, so testing it against dicts keeps the assertion about the rule
    rather than about the SQL, and lets one fixture cover all three metrics.
    """
    return [
        {"label": "top", "label_id": 1, "count": 9, "completion_tokens": 90, "total_tokens": 2790},
        {"label": "mid", "label_id": 2, "count": 3, "completion_tokens": 900, "total_tokens": 1200},
        {"label": "low", "label_id": None, "count": 2, "completion_tokens": 500, "total_tokens": 700},
    ]


def test_the_graph_sizes_every_bar_against_the_leader():
    bars, ranked = analytics.leaders_chart(_board_rows(), "total_tokens")
    assert ranked == 3 and len(bars) == 3
    assert [b["label"] for b in bars] == ["top", "mid", "low"], "the board's order is kept"
    assert bars[0]["pct"] == 100.0
    assert bars[1]["pct"] == round(1200 / 2790 * 100, 1)
    assert bars[2]["pct"] == round(700 / 2790 * 100, 1)
    # The figure travels beside the length: the page has to be able to print the number, because a
    # bar that only *looks* longer is unreadable to a screen reader and in monochrome.
    assert [b["value"] for b in bars] == [2790, 1200, 700]
    assert bars[2]["label_id"] is None


def test_a_bar_measures_the_metric_the_board_is_ranked_on():
    """Switching the metric moves both the scale and the longest bar, not only the highlight.

    `tokens_out` reads `completion_tokens`, so `mid` (900) leads while `top` (90) is a tenth of it —
    the ranking the SQL applies, restated as length. `requests` reads `count`.
    """
    out = analytics.leaders_chart(_board_rows(), "tokens_out")[0]
    assert [(b["label"], b["value"], b["pct"]) for b in out] == [
        ("top", 90, round(90 / 900 * 100, 1)),
        ("mid", 900, 100.0),
        ("low", 500, round(500 / 900 * 100, 1)),
    ], out
    requests = analytics.leaders_chart(_board_rows(), "requests")[0]
    assert [b["value"] for b in requests] == [9, 3, 2]


def test_an_unknown_metric_falls_back_to_the_default_scale():
    """`?metric=nonsense` is clamped by the handler before this runs, and the graph agrees with it."""
    bars, _ = analytics.leaders_chart(_board_rows(), "nonsense")
    assert bars[0]["pct"] == 100.0 and bars[0]["value"] == 2790


def test_a_board_whose_leader_is_zero_draws_no_bars_and_says_how_many_it_ranked():
    """Rows with nothing in the ranked column are real rows, and twelve empty tracks answer nothing.

    This is the "no engine reported usage" case the table's own tooltip names: the entries stay on
    the page, and the graph is the part that has no question to draw.
    """
    rows = [{"label": f"u{i}", "label_id": i, "count": 0,
             "completion_tokens": 0, "total_tokens": 0} for i in range(4)]
    bars, ranked = analytics.leaders_chart(rows, "total_tokens")
    assert bars == [] and ranked == 4


def test_the_graph_cuts_off_at_the_leaders_and_reports_the_whole_count():
    """`ranked` is the rows in, not the bars out — the caption needs the difference."""
    rows = [{"label": f"u{i}", "label_id": i, "count": 100 - i,
             "completion_tokens": 0, "total_tokens": 0} for i in range(30)]
    bars, ranked = analytics.leaders_chart(rows, "requests")
    assert len(bars) == analytics.LEADERS_CHART_LIMIT
    assert ranked == 30
    assert bars[0]["pct"] == 100.0
    # The twelfth bar is `rows[limit - 1]`, i.e. the entry whose count is 100 - (limit - 1).
    assert bars[-1]["pct"] == round((100 - (analytics.LEADERS_CHART_LIMIT - 1)) / 100 * 100, 1)


def test_no_bar_can_exceed_the_leader_however_the_rows_arrive():
    """The scale is the largest figure, not the first row, so an unsorted page cannot print 300 %."""
    rows = [{"label": "small", "label_id": 1, "count": 1, "completion_tokens": 0,
             "total_tokens": 10},
            {"label": "big", "label_id": 2, "count": 9, "completion_tokens": 0,
             "total_tokens": 90}]
    bars, _ = analytics.leaders_chart(rows, "total_tokens")
    assert bars[1]["pct"] == 100.0 and bars[0]["pct"] == round(10 / 90 * 100, 1)


def _seed_no_usage() -> dict:
    """Two accounts whose engines reported no token usage at all — the zero-leader page."""
    tag = uuid.uuid4().hex[:10]
    names = {n: f"nz-{n}-{tag}" for n in ("one", "two")}
    info: dict = {"names": names, "model": f"nz-{tag}"}

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            users = []
            for username in names.values():
                u = User(username=username, password_hash=hash_password("passw0rd123"),
                         is_admin=False)
                session.add(u)
                users.append(u)
            await session.commit()
            for u in users:
                await session.refresh(u)
            srv = Server(owner_id=users[0].id, name=f"srv-{tag}",
                         connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1")
            key = ClientKey(user_id=users[0].id, name=f"key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-nz")
            session.add_all([srv, key])
            await session.commit()
            await session.refresh(srv)
            await session.refresh(key)
            for u in users:
                session.add(RequestLog(
                    ts=utcnow(), model_requested=info["model"], model_resolved=info["model"],
                    user_id=u.id, key_id=key.id, server_id=srv.id, status=200,
                    latency_ms=50, prompt_tokens=0, completion_tokens=0,
                ))
            await session.commit()

    asyncio.run(_go())
    return info


def _seed_accounts(count: int) -> str:
    """`count` accounts, each with one served request of a distinct size, sharing one machine.

    Only the users board needs this shape, and it needs it cheap: the graph cuts off at twelve rows,
    so the caption test has to put more than twelve accounts on the board. One server and one key
    rather than one per account, because the board ranks the *account* that owns what was served and
    building thirty servers would cost more time than the assertion is worth. Token counts descend so
    every bar has a different length and no tie can hide which row is twelfth.
    """
    tag = uuid.uuid4().hex[:10]

    async def _go() -> None:
        factory = get_session_factory()
        # One hash reused: nobody signs in as these accounts, and a password hash each is most of
        # what this fixture would otherwise cost.
        pw = hash_password("passw0rd123")
        async with factory() as session:
            users = [User(username=f"many-{i}-{tag}", password_hash=pw, is_admin=False)
                     for i in range(count)]
            session.add_all(users)
            # `flush`, not commit-then-refresh: the ids are needed to build the log rows, and a
            # refresh per account is one round trip each for no extra guarantee.
            await session.flush()
            srv = Server(owner_id=users[0].id, name=f"srv-many-{tag}",
                         connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1")
            key = ClientKey(user_id=users[0].id, name=f"key-many-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-mn")
            session.add_all([srv, key])
            await session.flush()
            session.add_all([
                RequestLog(ts=utcnow(), model_requested=f"many-{tag}", model_resolved=f"many-{tag}",
                           user_id=u.id, key_id=key.id, server_id=srv.id, status=200,
                           latency_ms=50, prompt_tokens=(count - i) * 100, completion_tokens=10)
                for i, u in enumerate(users)
            ])
            await session.commit()

    asyncio.run(_go())
    return tag


def test_page_draws_bars_scaled_to_the_leader_and_prints_the_figure():
    """The ranking as length: one bar per entry, scaled to the leader, with the figure beside it."""
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        # Narrowed to this fixture's model: earlier tests in this file seed further accounts into the
        # same database, and an un-narrowed board would rank all of them, so a count of three bars
        # would be measuring test order rather than the page.
        r = client.get(f"/leaderboard?model={info['model']}")
        assert r.status_code == 200, r.text
        assert 'class="leaders"' in r.text, "the ranking is drawn as length as well as order"
        # One row per ranked entry, each carrying its name, its track and its figure: the three parts
        # are asserted by their own classes rather than by one regex over the whole block, so a
        # markup change reports which part went missing.
        assert len(re.findall(r'class="leader-row"', r.text)) == 3
        assert len(re.findall(r'class="leader-track"', r.text)) == 3
        assert len(re.findall(r'class="num leader-value"', r.text)) == 3
        widths = re.findall(r'width: ([\d.]+)%', r.text)
        assert widths[0] == "100.0", widths
        assert float(widths[1]) < float(widths[0]) > float(widths[2]), widths
        # The figure is text, next to its own bar: alice leads total_tokens with 2 790.
        assert "2,790" in r.text
        # The caption states the scale, so a reader is not left to infer what a bar means.
        assert "half the leader" in r.text
        assert "Total tokens" in r.text


def test_page_bars_follow_the_metric_in_the_query():
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        total = client.get(f"/leaderboard?model={info['model']}")
        out = client.get(f"/leaderboard?metric=tokens_out&model={info['model']}")
        # carol leads tokens_out with 900 against alice's 90, so the bar order and the widths move.
        assert float(re.search(r'width: ([\d.]+)%', out.text).group(1)) == 100.0
        assert out.text.index(info["names"]["carol"]) < out.text.index(info["names"]["alice"])
        assert re.findall(r'width: ([\d.]+)%', total.text) != re.findall(
            r'width: ([\d.]+)%', out.text)
        assert "Tokens out" in out.text


def test_page_keeps_the_table_and_drops_the_graph_when_nothing_was_measured():
    info = _seed_no_usage()
    with TestClient(app) as client:
        _login(client)
        # Narrowed to the model whose engines reported no usage, so this asserts on *this* board
        # rather than on the whole instance: other tests have seeded accounts with tokens, and an
        # un-narrowed board would legitimately draw their leader.
        r = client.get(f"/leaderboard?model={info['model']}")
        assert r.status_code == 200, r.text
        assert 'class="leaders"' not in r.text, "a board of empty tracks answers no question"
        assert "half the leader" not in r.text
        # The entries are still the board: a zero figure is a fact about the traffic, not a reason
        # to hide the row.
        assert info["names"]["one"] in r.text and info["names"]["two"] in r.text
        assert "<tbody>" in r.text


def test_the_graph_is_not_the_only_place_a_figure_appears():
    """Every bar's number is in the table too, so the graph can be the shortcut and not the source."""
    info = _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get(f"/leaderboard?model={info['model']}")
        body = r.text
        bars = re.findall(r'class="num leader-value">([\d,]+)</span>', body)
        assert bars, body
        table = body.split("<tbody>")[1]
        for value in bars:
            assert value in table, f"{value} is drawn as a bar and nowhere else"


def test_a_board_longer_than_the_graph_says_what_the_graph_left_out():
    """Fifteen accounts, twelve bars: the caption names the difference, and the table keeps the rest.

    Without the sentence a reader would conclude the fleet has twelve accounts, which is a claim the
    page cannot make — #651's rule that what is not shown is stated, not implied.
    """
    total = analytics.LEADERS_CHART_LIMIT + 3
    _seed_accounts(total)
    with TestClient(app) as client:
        _login(client)
        r = client.get("/leaderboard?board=users")
        assert r.status_code == 200, r.text
        assert len(re.findall(r'class="leader-row"', r.text)) == analytics.LEADERS_CHART_LIMIT
        assert f"Showing {analytics.LEADERS_CHART_LIMIT} of " in r.text, r.text
        # The board underneath is unaffected: the graph is a view, not a filter.
        assert len(re.findall(r"<tr>", r.text.split("<tbody>")[1])) >= total
