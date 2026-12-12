"""#806: the server card must not name a multi-resident family as a one-model engine, and it must
date the residency evidence it stores.

#440 (`7b338af`) moved oMLX from "keeps one model resident by default" to the multi-resident list in
`proxy/single_model.py`, on measurement from this fleet's own oMLX box — 332 turns on a model other
than the one it had just served with the load gate at p50 0.00 s. Two surfaces kept saying the
retracted thing: the Single-model-mode tooltip listed `(llama.cpp / LM Studio / oMLX)` as the engines
the flag suits, and the card printed the stored evidence sentence with no date beside it, so an
already-fingerprinted row keeps asserting a reason the router no longer holds until a fingerprint runs
again (#255 writes it on fingerprint cycles only).

Both halves are pinned here: the copy guard reads the families from `single_model._MULTI_RESIDENT` so
adding a family to that ruling and naming it in the tooltip fails the same test, and the render proves
the card dates its evidence rather than rewriting the row's observation.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, EngineType, Server, ShareScope, User
from buncha_ai.proxy.single_model import _MULTI_RESIDENT
from buncha_ai.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59997"

# The sentence #440 deleted, kept verbatim as the *stored* value: the row is a record of what one
# fingerprint cycle saw, and the fix is to date it, not to rewrite it.
STALE_EVIDENCE = (
    "omlx keeps one model resident by default, but it publishes no load state and a family default "
    "is a prior rather than an observation — inference leaves the flag off, and setting it by hand is "
    "the way to turn it on (#255)"
)
DATED_HEAD = "Evidence taken at the fingerprint of"
TOOLTIP_HEAD = "Run concurrent requests only for one model at a time"
FINGERPRINT_AT = datetime(2026, 12, 6, 1, 2, tzinfo=UTC)


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def _seed() -> dict:
    """Two oMLX servers, one off and one on, both carrying evidence from a fingerprint cycle.

    `off` is Big Mac's shape: the flag is off and the card has to say what the flag means and when it
    learned anything about the engine. `on` is the December shape: inference or a hand tick put the flag
    on, and the same date must appear beside that branch's sentence too.
    """
    suffix = uuid4().hex[:12]
    admin_name, admin_pass = f"smc-admin-{suffix}", "smcadminpass1"

    async def _go() -> dict:
        await _ensure_tables()
        factory = get_session_factory()
        async with factory() as s:
            admin = User(
                username=admin_name, password_hash=hash_password(admin_pass),
                is_admin=True, is_active=True,
            )
            s.add(admin)
            await s.flush()
            ids: dict[str, int] = {}
            for kind, flag in (("off", False), ("on", True)):
                srv = Server(
                    owner_id=admin.id, name=f"smc-{kind}-{suffix}",
                    connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                    engine_type=EngineType.omlx.value, share_scope=ShareScope.all,
                    single_model_mode=flag, single_model_evidence=STALE_EVIDENCE,
                    single_model_inferred_at=FINGERPRINT_AT,
                )
                s.add(srv)
                await s.flush()
                ids[kind] = srv.id
            await s.commit()
            return {"admin": (admin_name, admin_pass), "ids": ids, "suffix": suffix}

    return await _go()


# ------------------------------------------------------------------------ the copy guard


def test_the_single_model_copy_names_no_family_the_router_calls_multi_resident() -> None:
    """#440's ruling is a list in the code, so the tooltip is checked against that list.

    The families are read from `single_model._MULTI_RESIDENT` rather than hard-coded: a family added
    to that ruling may not be named in the sentence that tells an operator which engines the flag suits,
    and this fails if it is. `llama.cpp` and LM Studio are not in the list and are not asserted — the
    tooltip says what the flag does now, so which engines suit it is the operator's read of their box.
    """
    template = Path("packages/router/src/buncha_ai/templates/servers.html").read_text(encoding="utf-8")
    sentences = [line for line in template.splitlines() if TOOLTIP_HEAD in line]
    assert len(sentences) >= 2, "the owner's and the viewer's tooltip are both expected"
    for line in sentences:
        lowered = line.lower()
        for family in _MULTI_RESIDENT:
            assert family not in lowered, f"{family} is multi-resident per #440 and still named: {line[:120]}"
        assert "llama.cpp" not in lowered and "lm studio" not in lowered, (
            f"the tooltip names engine families again, which is how oMLX got in: {line[:120]}")


def test_the_field_comment_says_where_the_families_are_decided() -> None:
    """The comments a contributor reads before `single_model.py` must not contradict it.

    `max_concurrent` and `single_model_mode` each used to carry the same `(llama.cpp / LM Studio /
    oMLX)` list. The migration that added the column keeps its original wording on purpose — a
    migration is history — so this reads the model file only.
    """
    source = Path("packages/router/src/buncha_ai/models.py").read_text(encoding="utf-8")
    assert "(llama.cpp / LM Studio / oMLX)" not in source, "models.py still lists oMLX as a one-model engine"
    assert "single_model.py" in source, "the field comment no longer says where the families are derived"


# ------------------------------------------------------------------------ the card dates its evidence


def _card(page_text: str, name: str) -> str:
    """The card block for one server, so an assertion cannot borrow another card's line."""
    for chunk in page_text.split('<div class="card server-card')[1:]:
        if name in chunk:
            return chunk
    raise AssertionError(f"no card for {name}")


def test_the_card_says_when_the_evidence_was_taken() -> None:
    seed = asyncio.run(_seed())
    admin_name, admin_pass = seed["admin"]
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        page = client.get("/servers")
        assert page.status_code == 200
        for kind in ("off", "on"):
            card = _card(page.text, f"smc-{kind}-{seed['suffix']}")
            assert DATED_HEAD in card, f"the {kind} card states its evidence as current knowledge"
            assert FINGERPRINT_AT.strftime("%Y-%m-%d %H:%M") in card, f"the {kind} card dates nothing"
            assert STALE_EVIDENCE[:40] in card, (
                f"the {kind} card lost the observation the fingerprint wrote; dating it is the fix, "
                "rewriting the row is not")


def test_a_card_with_no_fingerprint_says_no_date() -> None:
    """A server that has never been fingerprinted has nothing to date — the absence stays an absence.

    #66's rule: an unmeasured thing reads as unmeasured, so the date line belongs to the row that has
    the timestamp and not to every card.
    """
    suffix = uuid4().hex[:12]
    admin_name, admin_pass = f"smc2-admin-{suffix}", "smc2adminpass1"

    async def _go() -> dict:
        await _ensure_tables()
        factory = get_session_factory()
        async with factory() as s:
            admin = User(
                username=admin_name, password_hash=hash_password(admin_pass),
                is_admin=True, is_active=True,
            )
            s.add(admin)
            await s.flush()
            srv = Server(
                owner_id=admin.id, name=f"smc-none-{suffix}",
                connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                engine_type=EngineType.omlx.value, share_scope=ShareScope.all,
            )
            s.add(srv)
            await s.commit()
            return {"id": srv.id, "suffix": suffix}

    created = asyncio.run(_go())
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        page = client.get("/servers")
        assert page.status_code == 200
        assert DATED_HEAD not in _card(page.text, f"smc-none-{created['suffix']}")
