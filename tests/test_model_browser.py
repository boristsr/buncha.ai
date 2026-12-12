"""#238: the Model Browser's two views, and the wire listing the first one must match.

The page used to answer "what can I request?" with a wider read than ``GET /v1/models``: tombstoned
rows (#88) and models on a server that does not speak the door being browsed (#192) were listed as
copyable ids, so an id pasted into a client answered 404. It now walks ``proxy/advertised.py`` — the
same read the wire uses — and gains the second purpose the page always had but never stated: an
inventory of every row, with the reason a row is not requestable shown instead of the row vanishing.

What this suite pins:

* *Requestable now* equals that account's ``GET /v1/models`` output on both doors — the comparison the
  maintainer asked for as a test rather than a claim (comment 6088), including the Anthropic door
  omitting virtual profile ids;
* a tombstoned row (#88), a model hidden by the server's access control (#99), a model behind the other
  door (#192, reported with what the probe actually found — #239), a switched-off or unreachable
  server, and a server that is not shared with this account, are each absent from the requestable list
  and labelled with exactly that reason in the inventory, where they are deliberately not copyable;
* the privacy toggle reproduces a privacy-mode key's narrower list — privacy mode is the only thing
  that ever distinguishes a key from the account owning it, since sharing and profile access are per
  account;
* the identity picker is an admin diagnostic: it renders another account's view, changes no share
  state (#141, #243), and reveals nothing to a non-admin who passes it — and a preview answers
  routability only, so a refusal never describes sharing between two other accounts (#238's answer).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelAccessMode,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _tombstone_leftover_profiles():
    """Conftest's per-test sweep tombstones leftover *servers* only, and a pool whose members are gone
    is still listed (`accessible_profiles` checks the profile, not its pool) — so an assertion that
    compares a whole listing would read the previous test's profile as if it were still requestable.
    Same isolation rule as conftest's server sweep (#148)."""
    yield

    async def _go() -> None:
        async with get_session_factory()() as s:
            for p in (await s.exec(
                select(VirtualProfile).where(VirtualProfile.deleted_at.is_(None))
            )).all():
                p.deleted_at = utcnow()
                s.add(p)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- seeding helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _admin_id() -> int:
    return _user_id(ADMIN_USER)


def _create_user(client: TestClient, username: str, password: str) -> int:
    client.get("/servers")  # pick up a csrf cookie
    r = client.post(
        "/users",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code in (200, 303), r.text
    return _user_id(username)


def _seed_server(
    name: str, owner_id: int, *, share_scope: ShareScope = ShareScope.owner,
    protocols: list[str] | None = None, enabled: bool = True,
    status: ServerStatus | None = None,
    mode: ModelAccessMode | None = None, selection: list[str] | None = None,
) -> int:
    """A direct-mode server, written the way discovery would leave it.

    ``protocols`` writes ``protocols_json`` directly: the engine probe is that column's only writer
    (#239), so a test that wants a server claimed on one door stands in for the probe, exactly as
    ``test_anthropic_passthrough`` does. ``enabled``/``status`` and ``mode``/``selection`` arm the #33
    and #99 refusals the inventory has to name.
    """
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=share_scope, enabled=enabled,
                protocols_json=json.dumps(protocols) if protocols is not None else "[]",
                model_access_mode=mode or ModelAccessMode.blocklist,
                model_selection_json=json.dumps(selection or []),
                **({"status": status} if status is not None else {}),
            )
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str, *, tombstoned: bool = False) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(
                server_id=server_id, model_id=model_id,
                **({"deleted_at": utcnow()} if tombstoned else {}),
            ))
            await s.commit()

    asyncio.run(_go())


def _seed_profile(owner_id: int, name: str, entries: list[str],
                  share_scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(
                owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                entries_json=json.dumps([{"model": m} for m in entries]),
                share_scope=share_scope,
            )
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


def _mint_key(client: TestClient, *, privacy: bool = False) -> str:
    """Mint a client key for the logged-in account and return the shown-once secret."""
    r = client.post("/admin/api/v1/keys", json={"name": f"mb-{uuid.uuid4().hex[:8]}",
                                                "privacy_mode": privacy})
    assert r.status_code in (200, 201), r.text
    return r.json()["key"]


def _wire_ids(client: TestClient, key: str, *, anthropic: bool = False) -> set[str]:
    """What that key sees on the wire: ``GET /v1/models`` at the chosen door."""
    headers = {"Authorization": f"Bearer {key}"}
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
    r = client.get("/v1/models", headers=headers)
    assert r.status_code == 200, r.text
    return {entry["id"] for entry in r.json()["data"]}


# --------------------------------------------------------------------------- page reading helpers
def _section(html: str, heading: str, ends_at: str) -> str:
    """One `<h2>` section, cut at `ends_at`.

    The Virtual profiles section is cut at `</main>` because it is the last one on the page: what used
    to end it was the page's own copy script, and #281 moved that into `/static`, so it is no longer
    part of the rendered HTML.
    """
    start = html.find(f"<h2>{heading}")
    assert start != -1, f"missing heading {heading}"
    end = html.find(ends_at, start + 1)
    assert end != -1, f"section {heading} never ends"
    return html[start:end]


def _copyable_ids(fragment: str) -> set[str]:
    return set(re.findall(r'<code class="copyable">([^<]+)</code>', fragment))


def _requestable_ids(html: str) -> set[str]:
    """Every id the page offers to copy: the concrete rows plus the profile ids listed beside them."""
    concrete = _section(html, "Requestable now", "<h2>Bare model ids")
    pools = _section(html, "Virtual profiles", "</main>")
    return _copyable_ids(concrete) | _copyable_ids(pools)


def _fleet_row(html: str, public_id: str) -> str:
    """The inventory row carrying this id, so an assertion addresses one row rather than the page."""
    row = re.search(r"<tr>\s*<td><code[^>]*>" + re.escape(public_id) + r"</code></td>.*?</tr>",
                    html, re.DOTALL)
    assert row is not None, f"no inventory row for {public_id}"
    return row.group(0)


# --------------------------------------------------------------------------- the two views agree with the wire
def test_the_requestable_list_is_what_that_key_sees_on_the_wire():
    """The maintainer's guard (comment 6088): *Requestable now* is not a claim about the wire, it is
    the wire's own listing for the account being viewed — concrete ids and profile ids alike."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"mb-own-{tag}", _admin_id())
        _seed_model(sid, f"solo-{tag}")
        peer = _seed_server(f"mb-peer-{tag}", _create_user(c, f"mb-host-{tag}", "hostpassword1"),
                            share_scope=ShareScope.all)
        _seed_model(peer, f"gift-{tag}")
        _seed_profile(_admin_id(), f"pool-{tag}", [f"solo-{tag}"])

        wire = _wire_ids(c, _mint_key(c))
        assert wire == {f"mb-own-{tag}/solo-{tag}", f"mb-peer-{tag}/gift-{tag}",
                        f"{ADMIN_USER}/pool-{tag}"}
        page = c.get("/models").text
        assert _requestable_ids(page) == wire
        assert "as you" in page


def test_the_anthropic_door_matches_the_messages_listing_and_drops_pool_ids():
    """The door is a request property, so switching it switches the list: only servers probed on that
    wire contribute rows, and pool ids never appear on the Messages door (#163)."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        both = _seed_server(f"mb-both-{tag}", _admin_id(), protocols=["openai", "anthropic"])
        _seed_model(both, f"talker-{tag}")
        plain = _seed_server(f"mb-plain-{tag}", _admin_id(), protocols=["openai"])
        _seed_model(plain, f"quiet-{tag}")
        _seed_profile(_admin_id(), f"pool-{tag}", [f"talker-{tag}"])

        key = _mint_key(c)
        assert _wire_ids(c, key) == {f"mb-both-{tag}/talker-{tag}", f"mb-plain-{tag}/quiet-{tag}",
                                     f"{ADMIN_USER}/pool-{tag}"}
        anthropic = _wire_ids(c, key, anthropic=True)
        assert anthropic == {f"mb-both-{tag}/talker-{tag}"}

        page = c.get("/models?protocol=anthropic").text
        assert _copyable_ids(_section(page, "Requestable now", "<h2>Bare model ids")) == anthropic
        # The pool is not offered on this door, and the page says why instead of showing an empty table.
        assert f"{ADMIN_USER}/pool-{tag}" not in page
        assert "lists concrete engine models only" in page


# --------------------------------------------------------------------------- rows the wire refuses, labelled not hidden
def test_a_tombstoned_model_is_not_offerable_and_says_so_in_the_inventory():
    """#88: a row the engine stopped advertising is not routable, so it must not be a copyable id — and
    the inventory keeps it visible with its reason, which is what an operator goes there to learn."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"mb-tomb-{tag}", _admin_id())
        _seed_model(sid, f"gone-{tag}", tombstoned=True)
        _seed_model(sid, f"here-{tag}")

        assert _wire_ids(c, _mint_key(c)) == {f"mb-tomb-{tag}/here-{tag}"}
        page = c.get("/models").text
        assert f"mb-tomb-{tag}/gone-{tag}" not in page
        assert f"mb-tomb-{tag}/here-{tag}" in page

        fleet = c.get("/models?view=all").text
        gone = _fleet_row(fleet, f"mb-tomb-{tag}/gone-{tag}")
        assert "the engine no longer advertises it (#88)" in gone
        assert "not here" in gone
        assert f'data-copy="mb-tomb-{tag}/gone-{tag}"' not in fleet
        assert "the engine no longer advertises it" not in _fleet_row(
            fleet, f"mb-tomb-{tag}/here-{tag}")
        assert f'data-copy="mb-tomb-{tag}/here-{tag}"' in fleet


def test_a_model_hidden_by_the_access_control_is_labelled_not_dropped():
    """#99: an allowlist that excludes a model hides it from the wire, so the requestable list must drop
    it; the inventory states the access control as the reason instead of losing the row."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"mb-avail-{tag}", _admin_id(), mode=ModelAccessMode.allowlist,
                           selection=[f"kept-{tag}"])
        _seed_model(sid, f"kept-{tag}")
        _seed_model(sid, f"blocked-{tag}")

        assert _wire_ids(c, _mint_key(c)) == {f"mb-avail-{tag}/kept-{tag}"}
        assert f"mb-avail-{tag}/blocked-{tag}" not in c.get("/models").text

        fleet = c.get("/models?view=all").text
        assert "hidden by the model access control on this server (#99)" in _fleet_row(
            fleet, f"mb-avail-{tag}/blocked-{tag}")
        assert f'data-copy="mb-avail-{tag}/blocked-{tag}"' not in fleet


def test_a_model_behind_the_other_door_is_labelled_with_what_the_probe_found():
    """#192 with #239's honesty: an OpenAI-only server's models are not requestable at the Messages
    door, and the reason names the other door plus what the probe actually reported — an unprobed
    server reads as unknown, never as a refusal it never earned."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        probed = _seed_server(f"mb-probed-{tag}", _admin_id(), protocols=["openai"])
        _seed_model(probed, f"openai-only-{tag}")
        unseen = _seed_server(f"mb-unseen-{tag}", _admin_id())  # "[]" = nobody has probed it
        _seed_model(unseen, f"unprobed-{tag}")

        key = _mint_key(c)
        # The OpenAI floor keeps the unprobed server routable, so both rows are requestable there.
        assert _wire_ids(c, key) == {f"mb-probed-{tag}/openai-only-{tag}",
                                     f"mb-unseen-{tag}/unprobed-{tag}"}
        assert _wire_ids(c, key, anthropic=True) == set()

        fleet = c.get("/models?view=all&protocol=anthropic").text
        assert "reachable only over the OpenAI door; this server reports openai" in _fleet_row(
            fleet, f"mb-probed-{tag}/openai-only-{tag}")
        assert "reachable only over the OpenAI door; this server reports no protocol probe yet" in (
            _fleet_row(fleet, f"mb-unseen-{tag}/unprobed-{tag}"))

        openai_fleet = c.get("/models?view=all&protocol=openai").text
        unprobed_row = _fleet_row(openai_fleet, f"mb-unseen-{tag}/unprobed-{tag}")
        assert "requestable" in unprobed_row
        assert "reachable only over" not in unprobed_row


def test_the_inventory_keeps_an_unreachable_server_and_names_the_refusal():
    """A server switched off (#33) or marked degraded contributes nothing to the wire, so its rows are
    not requestable — but the inventory keeps them and says which of the two it is."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        off = _seed_server(f"mb-off-{tag}", _admin_id(), enabled=False)
        _seed_model(off, f"dark-{tag}")
        sick = _seed_server(f"mb-degraded-{tag}", _admin_id(), status=ServerStatus.degraded)
        _seed_model(sick, f"sick-{tag}")

        assert _wire_ids(c, _mint_key(c)) == set()
        assert "mb-off-" not in c.get("/models").text

        fleet = c.get("/models?view=all").text
        assert "switched off by its operator (#33)" in _fleet_row(fleet, f"mb-off-{tag}/dark-{tag}")
        assert "offline right now, so there is no route to it" in _fleet_row(
            fleet, f"mb-degraded-{tag}/sick-{tag}")


# --------------------------------------------------------------------------- the two filters
def test_the_privacy_toggle_reproduces_a_privacy_keys_narrower_list():
    """Privacy mode is the only thing that ever distinguishes a key from its owner (#238's check), so
    one checkbox has to reproduce what such a key sees: its own servers only, shared servers gone."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        host = _create_user(c, f"mb-host-{tag}", "hostpassword1")
        theirs = _seed_server(f"mb-theirs-{tag}", host, share_scope=ShareScope.all)
        _seed_model(theirs, f"their-model-{tag}")
        mine = _seed_server(f"mb-mine-{tag}", _admin_id())
        _seed_model(mine, f"my-model-{tag}")

        assert f"mb-theirs-{tag}/their-model-{tag}" in _wire_ids(c, _mint_key(c))
        private_ids = _wire_ids(c, _mint_key(c, privacy=True))
        assert private_ids == {f"mb-mine-{tag}/my-model-{tag}"}

        assert f"mb-theirs-{tag}/their-model-{tag}" in c.get("/models").text
        toggled = c.get("/models?privacy=on").text
        assert _requestable_ids(toggled) == private_ids
        assert "as a privacy-mode key" in toggled
        # The inventory narrows the same way, so a privacy preview explains a privacy key's world.
        assert f"mb-theirs-{tag}/their-model-{tag}" not in c.get("/models?view=all&privacy=on").text


def test_the_identity_picker_is_an_admin_diagnostic_that_leaks_nothing_to_anyone_else():
    """An admin may render another account's requestable list (#238's answer) — read-only, changing no
    share state (#141, #243). A non-admin passing the same parameter gets their own list, and an unknown
    name is answered rather than silently falling back."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        alice = _create_user(c, f"mb-alice-{tag}", "alicepassword1")
        bob = _create_user(c, f"mb-bob-{tag}", "bobpassword1")
        _seed_model(_seed_server(f"mb-alice-{tag}", alice), f"alice-model-{tag}")
        _seed_model(_seed_server(f"mb-bob-{tag}", bob), f"bob-model-{tag}")

        as_bob = c.get(f"/models?as_user=mb-bob-{tag}").text
        assert _requestable_ids(as_bob) == {f"mb-bob-{tag}/bob-model-{tag}"}
        assert f"mb-alice-{tag}/alice-model-{tag}" not in as_bob
        assert "as mb-bob-" in as_bob

        # Sharing is unchanged by looking at it: Bob's server is still owner-scope for nobody else.
        with TestClient(app) as a:
            _login_as(a, f"mb-alice-{tag}", "alicepassword1")
            assert _requestable_ids(a.get(f"/models?as_user=mb-bob-{tag}").text) == {
                f"mb-alice-{tag}/alice-model-{tag}"}
            assert f"mb-bob-{tag}/bob-model-{tag}" not in a.get("/models?view=all").text

        # The admin owns no server here, so an unmatched name falls back to an honest empty own view.
        ghost = c.get("/models?as_user=nobody-here").text
        assert "No active account named" in ghost
        assert _requestable_ids(ghost) == set()


def test_the_identity_picker_finds_an_account_in_any_case():
    """#677: the filter resolves the account the admin meant, not only the spelling they typed.

    The notice is the only feedback this control gives when a name misses, so a lookup that folded
    for uniqueness but not here would say "no active account named X" about an account that exists
    — and a create with that spelling is already refused as its duplicate.
    """
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        bob = _create_user(c, f"mb-bob-{tag}", "bobpassword1")
        _seed_model(_seed_server(f"mb-bob-{tag}", bob), f"bob-model-{tag}")

        page = c.get(f"/models?as_user=MB-BOB-{tag}").text
        assert "No active account named" not in page
        assert _requestable_ids(page) == {f"mb-bob-{tag}/bob-model-{tag}"}


def test_the_inventory_is_the_accounts_own_scope_for_a_user_and_the_fleet_for_an_admin():
    """*All known rows* is an inventory, not a fleet-wide disclosure: an account sees its own servers
    plus what is shared to it, while an operator's view is the fleet — with the access rule stated as
    the reason for a server that is not shared with them."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        carol = _create_user(c, f"mb-carol-{tag}", "carolpassword1")
        _create_user(c, f"mb-outside-{tag}", "outsidepwd1")
        sid = _seed_server(f"mb-carol-{tag}", carol)  # owner scope: nobody else may route to it
        _seed_model(sid, f"private-{tag}")

        with TestClient(app) as me:
            _login_as(me, f"mb-carol-{tag}", "carolpassword1")
            assert f"mb-carol-{tag}/private-{tag}" in me.get("/models?view=all").text
        with TestClient(app) as no:
            _login_as(no, f"mb-outside-{tag}", "outsidepwd1")
            assert f"mb-carol-{tag}/private-{tag}" not in no.get("/models?view=all").text

        fleet = c.get("/models?view=all").text
        assert f"mb-carol-{tag}/private-{tag}" in fleet
        assert "not shared with this account" in _fleet_row(fleet, f"mb-carol-{tag}/private-{tag}")


# --------------------------------------------------------------------------- the preview's scope (#238's answer)
def test_a_preview_of_another_account_says_routable_or_not_and_names_no_sharing():
    """The answer to "may an admin preview another account's list?" is that the preview is a routability
    answer, not a sharing report (#238).

    A refusal on somebody else's server used to be labelled *"not shared with this account"*, which on a
    preview describes a relationship between two other people. The row keeps its answer and loses the
    relationship: the page says the id is not requestable for that account and points at the Servers
    page, where an admin already reads a foreign server's scope and grantee list (#141). The admin's own
    view keeps the old wording — there the account being described is the reader's own.
    """
    tag = uuid.uuid4().hex[:8]
    theirs = f"mb-carol-{tag}"
    mine = f"mb-mine-{tag}"
    with TestClient(app) as c:
        _login(c)
        # A second operator, so the preview has an admin account to render: a normal account's inventory
        # never contains a server it may not reach, so the access reason only ever appears for an admin
        # (the fleet view) or under the privacy toggle.
        carol = _create_user(c, theirs, "carolpassword1")
        op = c.post("/admin/api/v1/users", json={"username": f"mb-op-{tag}",
                                                 "password": "oppassword1", "is_admin": True})
        assert op.status_code in (200, 201), op.text
        _seed_model(_seed_server(theirs, carol), f"kept-{tag}")  # owner scope: nobody else routes here
        _seed_model(_seed_server(mine, _admin_id()), f"own-{tag}")

        preview = c.get(f"/models?as_user=mb-op-{tag}&view=all").text
        row = _fleet_row(preview, f"{theirs}/kept-{tag}")
        assert "not requestable by this account" in row
        assert "shared with" not in row, "a preview must not describe sharing between two other accounts"
        assert f"{mine}/own-{tag}" in preview, "the other operator's own rows are still listed"
        assert "Previewing mb-op-" in preview and "on the Servers page" in preview

        # The same inventory read as the reader's own account: the account being described is the reader,
        # so naming the rule that refused the row is the diagnostic they came for.
        own = c.get("/models?view=all").text
        assert "not shared with this account" in _fleet_row(own, f"{theirs}/kept-{tag}")
        assert "Previewing" not in own


# --------------------------------------------------------------------------- what the page says about a pool (#238's prose half)
def test_the_messages_view_says_a_pool_still_resolves_on_that_wire():
    """A pool is not *listed* on the Messages door, and the paragraph explaining that used to stop there.

    The reader on the Messages chip concluded their alias was broken on Claude Code: #163 ships profiles
    as Claude-style aliases, resolution is protocol-filtered, and the Messages door routes a pool id
    end to end (`test_anthropic_passthrough.py::test_profiles_act_as_claude_aliases_end_to_end`). What
    that door omits is the two read surfaces — the Anthropic-shaped listing and
    ``GET /v1/models/{id}`` — so the page now says the gap is in the listing, not in the wire.
    """
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"mb-pool-{tag}", _admin_id())
        _seed_model(sid, f"served-{tag}")
        _seed_profile(_admin_id(), f"alias-{tag}", [f"mb-pool-{tag}/served-{tag}"])

        pools = _section(c.get("/models?protocol=anthropic").text, "Virtual profiles", "</main>")
        assert "gap in the listing, not in the wire" in pools
        assert "resolves through the same protocol-filtered path" in pools
        assert "lists concrete engine models only" in pools, "the old true sentence still has to be true"


def test_the_profile_id_column_says_the_router_answers_it_on_either_door():
    """The column tooltip claimed "no engine answers it" — true of the engine, and the reason a pool is
    not listed here, but it reads as though nothing answers it either. The router does, on both doors."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"mb-tip-{tag}", _admin_id())
        _seed_model(sid, f"served-{tag}")
        _seed_profile(_admin_id(), f"tip-{tag}", [f"mb-tip-{tag}/served-{tag}"])

        pools = _section(c.get("/models").text, "Virtual profiles", "</main>")
        assert "no engine answers it" not in pools
        assert "the router answers it on either door" in pools


def test_the_door_tooltip_explains_what_a_door_is_and_what_changing_it_means():
    """#761: the filter bar's `Door:` label needs a tooltip explaining what a door is (one client-facing
    API surface), that the router serves two (OpenAI /v1 and Anthropic Messages), and what switching
    the door does (re-answers the page the way that door's listing would)."""
    with TestClient(app) as c:
        _login(c)
        page = c.get("/models").text

    # The tooltip is present and explains both the concept and the effect.
    assert 'title="A door is one client-facing API surface' in page
    assert "The router serves two:" in page
    assert "OpenAI-compatible /v1" in page
    assert "Anthropic Messages (/v1/messages)" in page
    assert "Switching the door re-answers this page" in page
    assert "only models an engine on that door can serve appear under Requestable now" in page
    assert "a Messages request names concrete engine models only, never a virtual profile" in page
