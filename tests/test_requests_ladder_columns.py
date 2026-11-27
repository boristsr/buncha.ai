"""#471: the requests read carries the two facts the ownership ladder is made of.

SPEC-P1's ruled order — Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other
Low (#386 comment 14113) — is a comparison between *tiers* and *whose machine this is*. Both facts
have been in the database since the ladder was built, and neither reached `GET
/admin/api/v1/analytics/requests`, so `scripts/queue_guard.py` could only report `nodata` for the
half of SPEC-P1 (and of SPEC-F2) that needs them whenever it measured a router over its API — which
is how the fleet is normally looked at. A ruled reversal with no remote instrument cannot be told
apart from a bug; that was the argument for carrying the columns rather than leaving the check to a
shell on the machine holding the database.

What the row now carries, and what each is allowed to say:

* `key_priority` / `request_priority` — the rungs the router put this request on. They ride a masked
  row, like `error_class` and #315's `backlog_alt_rank`: the tier is the router's own admission
  decision, not an identity behind the request.
* `caller_is_owner` — the ladder's relation, derived here from the row's account and the resolved
  server's owner. The owner's id and username are **not** on the row: #206 puts `owner_id`/`owner`
  among the server fields a grantee never sees, and every caller whose request ran on a machine
  shared to them reads this listing. A relation answers the ladder's question without naming anyone.

And the #66 shapes, which are the point of the ticket as much as the columns are: a tier is NULL
where nothing was recorded (a keyless request, or a row an older router wrote), never `low`; and
`caller_is_owner` is NULL where no machine was resolved — a refusal has no machine to be owned by,
the same silence #133 leaves on `server_id`.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    AUTH_SOURCE_ANONYMOUS,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    User,
    utcnow,
)
from llm_router.monitor import analytics
from llm_router.security import hash_password

from fastapi.testclient import TestClient

ADMIN_USER = "admin"
ADMIN_PASS = "admin-pass-123"


def _run(fn):
    """One query against the test database, the way the other analytics reads are driven."""

    async def _go():
        async with get_session_factory()() as session:
            return await fn(session)

    return asyncio.run(_go())


def _seed_ladder() -> dict:
    """One owner, one guest, and the four rows that separate every rung the row has to report.

    ``owner`` owns server S. All rows share one unique model so the read can be filtered to them:

      R1 owner on S          tier high    -> the caller owns this machine (True)
      R2 guest on S          tier high    -> a stranger on somebody else's machine (False)
      R3 guest on no machine tier medium  -> a refusal: no machine, so no owner (None)
      R4 keyless on S        no tier      -> nothing was recorded, which is not "low"
    """
    tag = uuid.uuid4().hex[:10]
    owner, guest = f"ladder-owner-{tag}", f"ladder-guest-{tag}"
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

            srv = Server(owner_id=u_o.id, name=f"ladder-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)

            def mk_key(user_id: int, name: str, tier: KeyPriority) -> ClientKey:
                return ClientKey(user_id=user_id, name=name, priority=tier,
                                 key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-lad")

            k_o = mk_key(u_o.id, f"ladder-owner-key-{tag}", KeyPriority.high)
            k_g = mk_key(u_g.id, f"ladder-guest-key-{tag}", KeyPriority.high)
            session.add_all([k_o, k_g])
            await session.commit()
            await session.refresh(k_o)
            await session.refresh(k_g)

            model = f"ladder-{tag}"

            def row(user_id, key_id, server_id, tier, asked, **kw) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=user_id, key_id=key_id, server_id=server_id, status=kw.pop("status", 200),
                    latency_ms=100, key_priority=tier, request_priority=asked, **kw,
                )

            session.add_all([
                row(u_o.id, k_o.id, srv.id, KeyPriority.high, KeyPriority.high),
                row(u_g.id, k_g.id, srv.id, KeyPriority.high, KeyPriority.low),
                row(u_g.id, k_g.id, None, KeyPriority.medium, KeyPriority.medium,
                    status=503, error_class="queue_full", queue_wait_ms=600_000),
                # #208's keyless caller: no account, no key, no tier. The router ranked it at
                # ANONYMOUS_RANK, but nothing asked for a tier, so none is written (#66).
                row(None, None, srv.id, None, None, auth_source=AUTH_SOURCE_ANONYMOUS),
            ])
            await session.commit()
            info.update(
                model=model, owner=owner, guest=guest, owner_id=u_o.id, guest_id=u_g.id,
                server_id=srv.id,
            )

    asyncio.run(_go())
    return info


def _rows_for(info: dict, viewer_id: int | None) -> list[dict]:
    return _run(lambda s: analytics.recent_requests(
        s, since=utcnow() - timedelta(hours=1), user_id=viewer_id, limit=1000))


def _mine(rows: list[dict], model: str) -> list[dict]:
    return [r for r in rows if r["model"] == model]


def test_the_read_carries_the_tier_and_the_owner_relation():
    info = _seed_ladder()
    mine = _mine(_rows_for(info, None), info["model"])
    assert len(mine) == 4

    own = next(r for r in mine if r["username"] == info["owner"])
    assert own["key_priority"] == "high" and own["request_priority"] == "high"
    # The caller owns the machine the request ran on. This is the rung SPEC-P1 puts it on.
    assert own["caller_is_owner"] is True

    stranger = next(r for r in mine if r["username"] == info["guest"] and r["server_id"])
    assert stranger["key_priority"] == "high" and stranger["request_priority"] == "low"
    assert stranger["caller_is_owner"] is False


def test_a_refusal_has_no_machine_to_be_owned_by():
    """#133's silence, extended: a null-server row answers `caller_is_owner` with NULL, not False.

    "Not the owner" would be a verdict about a machine this attempt never reached, and it would fold
    a refusal into the stranger cohort SPEC-P1 compares waits against. The absence is the answer.
    """
    info = _seed_ladder()
    refused = next(r for r in _mine(_rows_for(info, None), info["model"]) if r["server_id"] is None)
    assert refused["error_class"] == "queue_full"
    assert refused["caller_is_owner"] is None


def test_a_keyless_row_records_no_tier_rather_than_a_neutral_one():
    """#208/#66: the router ranked this at `ANONYMOUS_RANK`, but no client asked for a tier.

    A guard that read "low" here would count keyless traffic as a tiered cohort and compare its
    waits against a rung the request was never in.
    """
    info = _seed_ladder()
    keyless = next(r for r in _mine(_rows_for(info, None), info["model"])
                   if r["auth_source"] == AUTH_SOURCE_ANONYMOUS)
    assert keyless["key_priority"] is None and keyless["request_priority"] is None
    assert keyless["anonymous"] is True
    # Keyless traffic on a machine it did not belong to: the relation is still a fact.
    assert keyless["caller_is_owner"] is False


def test_masking_hides_who_ran_here_and_never_whose_machine_it_was():
    """A server owner keeps the tiers and loses the identity — and no reader gets the owner named.

    #206's split is one-directional: the account behind a row is that account's, the machine's facts
    are the machine owner's. So R2, read by the owner of the machine it ran on, keeps the rung the
    router put it on (that is a fact about *this router's queue* on *their* engine) while its
    identities become labels. And because the row carries the relation rather than the owner id, the
    reverse leak — a guest learning whose engine answered them — has no column to leak from.
    """
    info = _seed_ladder()

    # The guest's row, not the keyless one: an anonymous row has no identity to mask (#208), so it
    # reads unmasked and would make this assertion answer a different question.
    as_owner = next(r for r in _mine(_rows_for(info, info["owner_id"]), info["model"])
                    if r["server_id"] == info["server_id"] and not r["anonymous"]
                    and r["username"] != info["owner"])
    assert as_owner["masked"] is True
    assert as_owner["username"] == analytics.OTHER_USER
    assert as_owner["key_id"] is None
    assert as_owner["key_priority"] == "high"
    assert as_owner["caller_is_owner"] is False

    # A guest reading their own row on a machine shared to them: still no owner identity anywhere.
    as_guest = [r for r in _mine(_rows_for(info, info["guest_id"]), info["model"])
                if r["server_id"] == info["server_id"]]
    assert as_guest, "the guest must see their own traffic on the shared machine"
    # `shadow_lease_owner` is the only other "owner" on the row and it names a *model* — #381's lease
    # says which model this machine is keeping, not whose account it is — so it is checked here
    # rather than excluded: a reader skimming the payload for an account name must not find one, and
    # that is the fact #471's shape was chosen to preserve.
    account_owner_keys = {"caller_is_owner"}
    for r in as_guest:
        assert r["caller_is_owner"] is False
        named = {k for k in r if "owner" in k} - account_owner_keys - {"shadow_lease_owner"}
        assert not named, f"#471 carries the relation, not the owner: {sorted(named)}"
        assert r["shadow_lease_owner"] is None or isinstance(r["shadow_lease_owner"], str)


def test_the_detail_read_shows_the_same_three_facts():
    """One builder, two reads: a page answering "why was *this* request refused" sees one shape."""
    info = _seed_ladder()
    listed = next(r for r in _mine(_rows_for(info, None), info["model"]) if r["server_id"] is None)
    detail = _run(lambda s: analytics.request_detail(
        s, log_id=listed["id"], user_id=None))
    assert detail is not None
    assert detail["key_priority"] == listed["key_priority"]
    assert detail["request_priority"] == listed["request_priority"]
    assert detail["caller_is_owner"] is None


def test_the_rest_route_carries_the_columns():
    """The ticket's gap was a *remote* one, so the proof is the route, not only the query."""
    info = _seed_ladder()
    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        r = c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                   "csrf_token": token}, follow_redirects=False)
        assert r.status_code == 303
        rows = [x for x in c.get("/admin/api/v1/analytics/requests?window=1h&limit=500").json()
                if x["model"] == info["model"]]
        assert len(rows) == 4
        for key in ("key_priority", "request_priority", "caller_is_owner"):
            assert all(key in x for x in rows), key
        served = next(x for x in rows if x["server_id"] and x["username"] == info["owner"])
        assert served["caller_is_owner"] is True and served["key_priority"] == "high"
