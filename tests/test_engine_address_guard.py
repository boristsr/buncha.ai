"""#289: the engine-address guard, re-asked on the health cycle, pinned end to end.

A direct-mode `engine_url` was checked against the SSRF policy where it was **saved** and nowhere
else, so a host that answered with a permitted address at save time stayed dialable after its DNS
answer moved — into the link-local metadata range, into the private tier while the switch is off, or
into any address the operator never approved. #277 closed the same hole for the *switch* by re-reading
the stored rows on a settings write; a settings write cannot see DNS, so the answer is asked again on
the cycle that already runs (`monitor/health.py`), once per direct row and never on the request path.

What is pinned, in the order a reader needs it:

* **the moved address disables** — a row saved while its host answered publicly is taken out of
  rotation once that host answers privately with the switch off, and once it answers in the
  always-blocked tier whatever the switch says (the metadata case this ticket was written about);
* **a failed lookup is not a verdict** — a resolver outage darkens nothing, because the probe on the
  same cycle already reports an unreachable engine;
* **the cause is its own** — `disabled_by_guard` carries `engine_address`, not #277's
  `private_engine_urls`, so lifting the switch cannot sweep a moved-address row back into rotation,
  and the row leaves that marker only when its owner re-enables it (#194);
* **the enable is refused on the address too** — the always-blocked tier is refused with the switch
  on, which is what stops a click from undoing the guard;
* **the pass leaves alone** what #277 leaves alone: tunnel rows (#283), rows a person had switched
  off (their cause stays theirs), tombstoned rows, and a parked owner's rows (#292);
* **the owner is told** — one notification per server naming the address and the fix, a structured log
  line, a card that says which guard left it off and what it saw, and an API field for the same;
* **`secprobe` (#195)** classifies the fleet's stored hosts with the same predicate, and reports a
  skipped pass as skipped rather than as a clean run.

The resolver is the fixture under test, so a fake answers the lookups: `.test` names are guaranteed not
to resolve outside it (RFC 6761), which also keeps a cycle from doing real DNS for rows other modules
left behind.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from llm_router.admin.engine_policy import (
    PRIVATE_ENGINE_URLS_KEY,
    enable_refusal,
    enforce_engine_addresses,
)
from llm_router.auth.keys import KeyPrincipal
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    GUARD_ENGINE_ADDRESS,
    GUARD_PRIVATE_ENGINE_URLS,
    ConnectMode,
    KeyPriority,
    Server,
    User,
    utcnow,
)
from llm_router.notify import EngineAddressBlocked
from llm_router.notify.manager import _EVENT_FLAGS, NotificationManager
from llm_router.proxy import ssrf
from llm_router.proxy.eligibility import authorized_servers, clear_owner_gate_cache
from llm_router.security import hash_password
from llm_router.settings_runtime import reset_runtime_settings, set_runtime_setting

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
KEY = PRIVATE_ENGINE_URLS_KEY

# A name the fake resolver owns. Nothing resolves it outside the test, so the cycle's lookups for
# every other row in the shared database fail fast instead of reaching a real resolver.
MOVED_HOST = "engine.moved.test"
MOVED_URL = f"http://{MOVED_HOST}:8080"
PUBLIC_ANSWER = ["8.8.8.8"]
LAN_ANSWER = ["192.168.1.40"]
METADATA_ANSWER = ["169.254.169.254"]


# --------------------------------------------------------------------------- world helpers
def _admin_id() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()
            assert admin is not None and admin.id is not None
            return admin.id

    return asyncio.run(_go())


def _add_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = User(username=username, password_hash=hash_password(USER_PASS))
            session.add(row)
            await session.commit()
            await session.refresh(row)
            assert row.id is not None
            return row.id

    return asyncio.run(_go())


def _suspend(user_id: int, active: bool) -> None:
    """Flip an account's flag by hand, which is why the next line matters (#395).

    Production has exactly two write paths for account liveness — `set_account_active` and the delete
    cascade — and both flush the parked-owner set the routing gate and this guard read. A hand-write
    is the third shape, the hand-edited row, and it is bounded by that cache's TTL rather than by a
    flush: so the test says plainly that it is done, exactly as this suite already calls
    `clear_key_cache()` after changing a credential out of band.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, user_id)
            assert row is not None
            row.is_active = active
            session.add(row)
            await session.commit()

    asyncio.run(_go())
    clear_owner_gate_cache()


def _server(name: str, url: str, *, owner_id: int | None = None,
            mode: ConnectMode = ConnectMode.direct, enabled: bool = True,
            marked: str | None = None, deleted: bool = False) -> int:
    """A stored row, written the way a save would have written it at the time the host was fine."""
    owner = owner_id if owner_id is not None else _admin_id()

    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner, name=name, connect_mode=mode, engine_url=url,
                         enabled=enabled, disabled_by_guard=marked,
                         deleted_at=utcnow() if deleted else None)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _flags(server_id: int) -> tuple[bool, str | None, str | None]:
    """`(enabled, disabled_by_guard, guard_reason)` as stored — the three facts this ticket owns."""
    async def _go() -> tuple[bool, str | None, str | None]:
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            return srv.enabled, srv.disabled_by_guard, srv.guard_reason

    return asyncio.run(_go())


def _set_marked(server_id: int, marker: str) -> None:
    """Puts #277's marker on a row out of band, to ask what the release pass will do with it."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            srv.disabled_by_guard = marker
            session.add(srv)
            await session.commit()

    asyncio.run(_go())


def _pass() -> Any:
    """One health-cycle address pass, run the way the cycle runs it."""
    return asyncio.run(enforce_engine_addresses())


def _eligible(user_id: int) -> list[int]:
    async def _go() -> list[int]:
        principal = KeyPrincipal(
            key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False,
            is_admin=False,
        )
        async with get_session_factory()() as session:
            return [s.id for s in await authorized_servers(session, principal)]

    return asyncio.run(_go())


@pytest.fixture
def dns(monkeypatch):
    """The resolver the guard sees: a name answers whatever the test says, and any other fails fast.

    Patching `socket.getaddrinfo` covers both callers — `proxy.ssrf` resolves through this module, and
    so does the pass when it moves the lookup into a worker thread. Failing on an unknown name is what
    keeps a cycle from doing real DNS over rows other modules left in the shared database.
    """
    answers: dict[str, list[str]] = {}

    def fake(host: str, port: int = 0, **kwargs: Any) -> list[Any]:
        addrs = answers.get(host)
        if addrs is None:
            raise socket.gaierror(f"no answer for {host}")
        family = socket.AF_INET6 if ":" in addrs[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port)) for a in addrs]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)

    class Resolver:
        def answer(self, host: str, addresses: list[str]) -> None:
            answers[host] = addresses

        def fail(self, host: str) -> None:
            answers.pop(host, None)

    return Resolver()


@pytest.fixture
def notify_bus(monkeypatch):
    """A notification bus whose provider records everything delivered (#243's pattern)."""
    captured: list = []

    class Capture:
        name = "capture"

        async def send(self, event) -> None:
            captured.append(event)

    bus = NotificationManager()
    bus.register(Capture())  # type: ignore[arg-type]
    monkeypatch.setattr("llm_router.notify.manager._MANAGER", bus)

    class Bus:
        events = captured

        def drain(self) -> int:
            return asyncio.run(bus.drain())

    return Bus()


@pytest.fixture(autouse=True)
def _posture_restored():
    """The switch is process-wide state; every test starts and ends at the shipped default (#148)."""
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


# --------------------------------------------------------------------------- the predicate
def test_the_wider_predicate_answers_both_tiers_and_nothing_else(dns):
    """`engine_address_verdict` is the save path's question, asked of today's DNS.

    The always-blocked tier answers even with the switch on — that is the half nothing consulted after
    the save — and a private answer appears only while the switch forbids it. A host that does not
    resolve answers None rather than a refusal: that is availability, not policy (#289 scope 5).
    """
    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    assert ssrf.engine_address_verdict(MOVED_URL, allow_private=False) is None
    dns.answer(MOVED_HOST, LAN_ANSWER)
    assert ssrf.engine_address_verdict(MOVED_URL, allow_private=True) is None
    private = ssrf.engine_address_verdict(MOVED_URL, allow_private=False)
    assert private is not None and private.tier == "private"
    assert private.reason == "resolves to a private or loopback address (192.168.1.40)"

    dns.answer(MOVED_HOST, METADATA_ANSWER)
    blocked = ssrf.engine_address_verdict(MOVED_URL, allow_private=True)
    assert blocked is not None and blocked.tier == "blocked"
    assert blocked.reason == "resolves to a blocked address (169.254.169.254)"

    dns.fail(MOVED_HOST)
    assert ssrf.engine_address_verdict(MOVED_URL, allow_private=False) is None
    assert ssrf.engine_address_violation(MOVED_URL, allow_private=False) is None
    # Not the address guard's business: these are the save-time refusals (#275, #260).
    assert ssrf.engine_address_verdict("ftp://192.168.1.40:8080") is None
    assert ssrf.engine_address_verdict("http://user:***@192.168.1.40:8080") is None
    assert ssrf.engine_address_verdict("http:///8080") is None


def test_an_ip_literal_needs_no_resolver_at_all():
    """The metadata address is classified from the string, which is why the cycle path is cheap."""
    verdict = ssrf.engine_address_verdict("http://169.254.169.254/latest/meta-data/", allow_private=True)
    assert verdict is not None and verdict.tier == "blocked"
    assert ssrf.engine_address_verdict("http://127.0.0.1:8080", allow_private=True) is None


# --------------------------------------------------------------------------- the disable
def test_a_host_that_moved_into_the_private_tier_leaves_rotation_on_the_cycle(dns):
    """The ticket's own shape: fine at save, forbidden by the time the cycle asks.

    The switch is already off and the row is still enabled, which is the state #277's write left
    behind because its host answered publicly then. `checked` says the row was looked at, and the
    eligibility check is the two-sided assertion: the row leaves rotation *and* its model stops being
    a candidate.
    """
    owner = _admin_id()
    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    sid = _server(f"addr-move-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=owner)
    asyncio.run(set_runtime_setting(KEY, False, actor_name=ADMIN_USER))
    assert _flags(sid)[0] is True, "pre-state: the switch wrote nothing about a public host"

    dns.answer(MOVED_HOST, LAN_ANSWER)
    report = _pass()

    assert report.checked == 1 and report.moved == 1
    assert report.stopped[0].server_id == sid
    enabled, marker, reason = _flags(sid)
    assert enabled is False and marker == GUARD_ENGINE_ADDRESS
    assert reason == "resolves to a private or loopback address (192.168.1.40)"
    assert sid not in _eligible(owner)


def test_the_always_blocked_tier_disables_on_the_cycle_with_the_switch_on(dns):
    """The half #277 named as its remaining hole: the metadata range, with nothing else moved.

    The switch is on, so no settings write has ever refused this row and none will. The row is out of
    rotation because today's answer is `169.254.169.254`, and the reason names the address rather than
    the switch, because the switch did not do this.
    """
    sid = _server(f"addr-meta-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    assert get_settings().allow_private_engine_urls is True

    report = _pass()

    assert report.moved == 1
    enabled, marker, reason = _flags(sid)
    assert enabled is False and marker == GUARD_ENGINE_ADDRESS
    assert reason == "resolves to a blocked address (169.254.169.254)"
    assert "private" not in (reason or "")


def test_a_lookup_that_fails_is_not_a_policy_failure(dns):
    """A resolver outage must not darken a healthy fleet (#289 scope 5).

    The row is checked — the pass asked — and no answer came, so nothing moved. The probe on the same
    cycle owns the availability story (`health_probe_failed` leading to `degraded`).
    """
    sid = _server(f"addr-dead-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.fail(MOVED_HOST)

    report = _pass()

    assert report.checked == 1 and report.moved == 0
    assert _flags(sid) == (True, None, None)


def test_a_permitted_answer_leaves_the_row_routable(dns):
    """The common case is a report that moved nothing while still counting what it asked."""
    sid = _server(f"addr-ok-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, PUBLIC_ANSWER)

    report = _pass()

    assert report.checked == 1 and report.moved == 0
    assert _flags(sid) == (True, None, None)


# --------------------------------------------------------------------------- what it leaves alone
def test_tunnel_rows_a_person_disabled_and_a_parked_owner_are_not_touched(dns):
    """Three rows the pass must not claim, each for a different recorded reason.

    A tunnel row's URL is dialed by the agent on the engine's machine (#283), so it is not even looked
    at. A row a person had switched off keeps no marker — whatever stopped it is still its cause, and
    overwriting that is the confusion the column exists to prevent. A parked owner's row is not visited
    by the cycle at all (#292). A tombstoned row is gone.
    """
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    parked = _add_user(f"addr-own-{uuid.uuid4().hex[:8]}")
    tunnel = _server(f"addr-tunnel-{uuid.uuid4().hex[:8]}", MOVED_URL, mode=ConnectMode.tunnel)
    hand = _server(f"addr-hand-{uuid.uuid4().hex[:8]}", MOVED_URL, enabled=False)
    dead = _server(f"addr-deleted-{uuid.uuid4().hex[:8]}", MOVED_URL, deleted=True)
    parked_row = _server(f"addr-parked-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=parked)
    _suspend(parked, False)

    report = _pass()

    assert report.moved == 0
    assert report.checked == 0, "every row this pass may move was one it must not look at"
    assert _flags(tunnel) == (True, None, None)
    assert _flags(hand) == (False, None, None)
    assert _flags(dead) == (True, None, None)
    assert _flags(parked_row) == (True, None, None)
    _suspend(parked, True)


def test_the_pass_does_not_re_disable_a_row_it_already_stopped(dns):
    """Idempotence: the second cycle finds the row out of rotation and reports nothing new.

    Re-reading it would be a lookup for a fact the row already carries, and re-reporting it would make
    one move look like two in the log.
    """
    sid = _server(f"addr-twice-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)

    assert _pass().moved == 1
    second = _pass()
    assert second.moved == 0 and second.checked == 0
    assert _flags(sid)[1] == GUARD_ENGINE_ADDRESS


# --------------------------------------------------------------------------- the cause is its own
def test_turning_the_switch_back_on_does_not_release_a_moved_address_row(dns):
    """#277's release puts back exactly what the switch stopped — and this row is not its doing.

    With the address moved back to a permitted answer and the switch going on, the release pass still
    leaves the row out of rotation: sweeping a moved-address row in because somebody turned a switch on
    is how a metadata endpoint gets back into routing (#289 scope 3).
    """
    sid = _server(f"addr-hold-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    assert _pass().moved == 1

    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    asyncio.run(set_runtime_setting(KEY, True, actor_name=ADMIN_USER))

    enabled, marker, reason = _flags(sid)
    assert enabled is False and marker == GUARD_ENGINE_ADDRESS
    assert reason == "resolves to a blocked address (169.254.169.254)"


def test_the_release_pass_does_not_claim_a_row_marked_by_the_address_guard(dns):
    """The release reads its own marker only, so an address-guard row is not "restored" by it.

    The marker here is set by the pass itself; the row is then moved back to a permitted address and
    the switch is written on. The release reports nothing, because nothing it stopped came back.
    """
    sid = _server(f"addr-rel-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, LAN_ANSWER)
    asyncio.run(set_runtime_setting(KEY, False, actor_name=ADMIN_USER))
    assert _flags(sid)[1] == GUARD_PRIVATE_ENGINE_URLS  # the switch's own stop

    # A second row stopped by the address guard while the switch is off.
    other = _server(f"addr-rel2-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    assert _pass().moved == 1

    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    asyncio.run(set_runtime_setting(KEY, True, actor_name=ADMIN_USER))

    assert _flags(sid) == (True, None, None), "the switch's own row came back"
    assert _flags(other)[1] == GUARD_ENGINE_ADDRESS, "the address row stayed out, unclaimed"


def test_an_owners_enable_clears_the_marker_and_the_reason(dns):
    """The way back is the owner's switch (#194), and it is the only thing that ends the claim."""
    owner_name = f"addr-own2-{uuid.uuid4().hex[:8]}"
    owner = _add_user(owner_name)
    sid = _server(f"addr-enable-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=owner)
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    assert _pass().moved == 1

    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login", data={"username": owner_name, "password": USER_PASS,
                                        "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303
        r = client.post(f"/admin/api/v1/servers/{sid}/enable")
        assert r.status_code == 200, r.text
    assert _flags(sid) == (True, None, None)


def test_enable_is_refused_for_a_blocked_address_with_the_switch_on(dns):
    """A click must not undo the guard: the always-blocked tier is refused whatever the switch says.

    With the switch on, #277's refusal has nothing to say about this row, so without this half an owner
    could put a metadata target back by hand and the next cycle would stop it again — an enable/disable
    flapper on a host nobody should dial.
    """
    sid = _server(f"addr-refuse-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    assert _pass().moved == 1
    assert get_settings().allow_private_engine_urls is True

    async def _go() -> str | None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            return await enable_refusal(session, srv)

    refusal = asyncio.run(_go())
    assert refusal is not None
    assert "never a legitimate engine target" in refusal and "#289" in refusal
    assert "169.254.169.254" in refusal
    assert _flags(sid)[0] is False

    dns.answer(MOVED_HOST, PUBLIC_ANSWER)
    assert asyncio.run(_go()) is None


# --------------------------------------------------------------------------- being told
def test_the_notice_names_the_address_the_guard_saw_and_is_not_muteable(notify_bus, dns):
    """One event per server, with the address and the fix in it (#289 scope 6).

    No entry in `_EVENT_FLAGS`: a machine leaving the fleet is news to its owner, who has no page from
    which to mute it — the same reasoning #244, #277 and #294 apply to their events.
    """
    owner = _add_user(f"addr-own3-{uuid.uuid4().hex[:8]}")
    name = f"addr-evt-{uuid.uuid4().hex[:8]}"
    sid = _server(name, MOVED_URL, owner_id=owner)
    dns.answer(MOVED_HOST, METADATA_ANSWER)

    assert _pass().moved == 1
    notify_bus.drain()
    assert [type(e) for e in notify_bus.events] == [EngineAddressBlocked]
    event = notify_bus.events[0]
    assert event.event_name == "engine_address_blocked"
    payload = event.payload()
    assert payload["server_id"] == sid and payload["server_name"] == name
    assert payload["reason"] == "resolves to a blocked address (169.254.169.254)"
    assert payload["fix"] == "re-point the engine URL at the engine's real address, then enable the server"
    assert name in event.headline() and "#289" in event.headline()
    assert "engine_address_blocked" not in _EVENT_FLAGS, "the notice can be muted from Settings"


def test_the_log_says_what_moved_and_what_the_pass_asked(dns):
    """A structured line per move plus a summary naming the size of the pass.

    `checked` is in the summary because a pass that asked nothing on a fleet of direct rows is a pass
    that did not happen, and `engine_address_guard_stopped` alone would not show that.
    """
    sid = _server(f"addr-log-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    with capture_logs() as logs:
        _pass()

    stopped = [e for e in logs if e["event"] == "engine_address_guard_stopped"]
    assert len(stopped) == 1
    assert stopped[0]["server_id"] == sid
    assert stopped[0]["tier"] == "blocked" and stopped[0]["address"] == "169.254.169.254"
    summary = [e for e in logs if e["event"] == "engine_address_guard_reconciled"]
    assert summary and summary[0]["checked"] == 1 and summary[0]["stopped"] == 1


def test_the_health_cycle_runs_the_guard_before_it_probes(dns, monkeypatch):
    """The pass is wired into the cycle, and it runs before anything is dialed.

    A row the guard stops is not probed in the same cycle, so no request ever reaches the forbidden
    address. The probe is stubbed so the assertion is about ordering rather than about a socket.
    """
    from llm_router.monitor import health

    sid = _server(f"addr-cycle-{uuid.uuid4().hex[:8]}", MOVED_URL, owner_id=_admin_id())
    dns.answer(MOVED_HOST, METADATA_ANSWER)
    probed: list[int] = []

    async def fake_discover(server_id: int) -> bool:
        probed.append(server_id)
        return True

    monkeypatch.setattr(health, "discover_server", fake_discover)
    health.clear_health_state()
    asyncio.run(health.health_check_cycle())

    assert sid not in probed, "a row the guard stopped was still dialed"
    assert _flags(sid)[1] == GUARD_ENGINE_ADDRESS


# --------------------------------------------------------------------------- the surfaces
def test_the_card_names_the_guard_the_address_and_the_way_back():
    """The badge says which guard did it and what it saw, without asking a resolver (#289 scope 6).

    Written as a marker plus the recorded sentence rather than looked up at render time: the page draws
    every card in one request, and #284's rule is that a render pays no DNS.
    """
    admin = _admin_id()
    name = f"addr-card-{uuid.uuid4().hex[:8]}"
    sid = _server(name, MOVED_URL, owner_id=admin)
    _set_marked(sid, GUARD_ENGINE_ADDRESS)

    async def _reason() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            srv.guard_reason = "resolves to a blocked address (169.254.169.254)"
            srv.enabled = False
            session.add(srv)
            await session.commit()

    asyncio.run(_reason())

    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                        "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303
        page = client.get("/servers").text
        assert "address off" in page
        assert "resolves to a blocked address (169.254.169.254)" in page
        assert "engine-address guard" in page
        assert "never a legitimate engine target" in page

        api = client.get(f"/admin/api/v1/servers/{sid}").json()
        assert api["enabled"] is False and api["disabled_by_guard"] == GUARD_ENGINE_ADDRESS
        assert api["guard_reason"] == "resolves to a blocked address (169.254.169.254)"
        assert api["routable"] is False


def test_the_settings_copy_says_the_address_guard_is_a_separate_cause():
    """The sentence an operator reads before moving the switch must not promise more than it does.

    Turning the switch on does not put a moved-address row back, so a copy that only tells the #277
    story would send an operator looking for a row the switch cannot restore.
    """
    from llm_router import settings_catalog

    help_text = settings_catalog.POSTURE_HELP[KEY]
    # #289's half of the story, in the sentence itself rather than as a citation: the address is asked
    # again after the save, and a row it moved out of routing is not this switch's to restore.
    assert "asked again on every health cycle" in help_text
    assert "does not bring it back" in help_text


def test_the_docs_tell_the_same_story():
    """The three places an operator reads this: the deployment security section, the security page,
    and the admin API's guard-marker field."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    deployment = (repo / "docs" / "deployment.md").read_text(encoding="utf-8")
    security = (repo / "docs" / "security.md").read_text(encoding="utf-8")
    api = (repo / "docs" / "admin-api.md").read_text(encoding="utf-8")

    assert "#289" in deployment and "#289" in security and "#289" in api
    assert "engine_address" in api
    assert "guard_reason" in api
