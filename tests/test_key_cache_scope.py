"""#449: who pays for a key-cache eviction.

`auth/keys.py` caches every resolved client key for 60 s so the proxy does not read the database per
request. Until #449 every write path that stopped a credential discarded the **whole** cache, and four of
those paths are things an ordinary active account may do to its own account: revoke one of its keys, change
its password with *revoke my credentials* ticked, delete itself. Mint-then-revoke is therefore a loop every
registration hands out, and each turn of it forces every other tenant's callers to re-read their keys and
be charged to the shared unauthenticated address bucket for the rest of the TTL.

What these tests pin is the scope of the eviction, on the routes rather than on the helper:

* revoking one key drops that key's entry, and nobody else's;
* retiring one account's credentials drops that account's entries, and nobody else's;
* the eviction helper counts what it dropped rather than emptying the map.

The other half of the promise is deliberately not tested here: a *multi-worker* deployment is still bounded
by the ≤60 s lookup TTL, because the cache is per process (#168 gap 4). That is what `docs/security.md` and
`docs/admin-api.md` say, and `tests/test_credential_revocation.py` pins the number.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient

from buncha_ai.auth.keys import cached_client_key, clear_key_cache, evict_user_keys
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- harness

def _login_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _create_user(username: str, password: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        created = admin.post(
            "/admin/api/v1/users", json={"username": username, "password": password}
        )
        assert created.status_code in (200, 201), created.text
        return created.json()["id"]


def _mint_raw_key(user_id: int, name: str) -> tuple[str, int]:
    """Write a key row for `user_id` and return its plaintext, which the route would have shown once.

    Written directly rather than through `POST /keys` because that route mints on the account holding the
    credential: the test needs two accounts' keys, and the cache is what is under measurement, not the
    minting rule.
    """
    raw = generate_client_key()

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = ClientKey(user_id=user_id, name=name, key_hash=hash_token(raw),
                            key_prefix=key_prefix(raw))
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return raw, asyncio.run(_go())


def _hit(raw_key: str) -> int:
    """One `/v1` call on this key: what populates the cache, and what the cache is for."""
    with TestClient(app) as c:
        return c.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"}).status_code


# --------------------------------------------------------------------------- the eviction's scope


def test_revoking_one_key_does_not_discard_another_accounts_cached_principal():
    """The mint→revoke loop (#449's exploitation) may not be a way to make everybody re-read their keys."""
    clear_key_cache()  # isolate from principals cached by earlier tests in this process
    uid_a = _create_user(f"evict-a-{uuid.uuid4().hex[:8]}", "evict-pass-1")
    uid_b = _create_user(f"evict-b-{uuid.uuid4().hex[:8]}", "evict-pass-1")
    raw_a, id_a = _mint_raw_key(uid_a, "evict-a")
    raw_b, _id_b = _mint_raw_key(uid_b, "evict-b")

    assert _hit(raw_a) == 200 and _hit(raw_b) == 200
    assert cached_client_key(raw_a) is not None and cached_client_key(raw_b) is not None, \
        "neither key reached the cache, so there is nothing here to evict"

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/keys/{id_a}").status_code == 204

    assert cached_client_key(raw_a) is None, "the revoked key kept its cached principal"
    assert cached_client_key(raw_b) is not None, \
        "revoking one key discarded another account's cached principal (#449)"
    assert _hit(raw_b) == 200
    clear_key_cache()


def test_retiring_one_accounts_credentials_leaves_another_accounts_cache_entry():
    """#288's *revoke my credentials* box stops that account's keys on this worker, and nothing else."""
    clear_key_cache()
    uid_a = _create_user(f"cred-a-{uuid.uuid4().hex[:8]}", "cred-pass-1")
    uid_b = _create_user(f"cred-b-{uuid.uuid4().hex[:8]}", "cred-pass-1")
    raw_a, _ = _mint_raw_key(uid_a, "cred-a")
    raw_b, _ = _mint_raw_key(uid_b, "cred-b")

    assert _hit(raw_a) == 200 and _hit(raw_b) == 200

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.patch(
            f"/admin/api/v1/users/{uid_a}",
            json={"password": "cred-pass-2", "require_reauthentication": True},
        )
        assert r.status_code == 200, r.text
        assert r.json()["keys_invalidated"] == 1

    assert _hit(raw_a) == 401, "the retired key still resolved on the worker that performed the change"
    assert cached_client_key(raw_a) is None, "the retired key kept its cached principal"
    assert cached_client_key(raw_b) is not None, \
        "one account's password change discarded another account's cached principal (#449)"
    clear_key_cache()


def test_the_eviction_helper_names_the_account_it_was_asked_about():
    """`evict_user_keys` reports how many entries it dropped, and leaves the rest of the map standing.

    The count is the part a caller can act on: a path that evicted nothing had nothing cached, which is a
    different fact from "the cache is empty now".
    """
    clear_key_cache()
    uid_a = _create_user(f"count-a-{uuid.uuid4().hex[:8]}", "count-pass-1")
    uid_b = _create_user(f"count-b-{uuid.uuid4().hex[:8]}", "count-pass-1")
    raw_a1, _ = _mint_raw_key(uid_a, "count-a1")
    raw_a2, _ = _mint_raw_key(uid_a, "count-a2")
    raw_b, _ = _mint_raw_key(uid_b, "count-b")
    for raw in (raw_a1, raw_a2, raw_b):
        assert _hit(raw) == 200

    assert evict_user_keys(uid_a) == 2, "both of the account's cached keys, not one and not all three"
    assert cached_client_key(raw_a1) is None and cached_client_key(raw_a2) is None
    assert cached_client_key(raw_b) is not None, "an eviction scoped to one account removed another's"
    assert evict_user_keys(uid_a) == 0, "evicting twice reports the second pass as nothing dropped"
    clear_key_cache()
