"""#452: sign-up has a second line, and it belongs to the whole deployment.

#290 capped sign-up per source address. That is the right shape for an office and the wrong shape for
a run: whoever is asking the form "does this username exist?" does not need one address, so a cap of
N per address is worth N per second and more. The maintainer ruled on 2026-12-13 (comment 23284) that
the fix is **not** a vaguer answer — the per-field message stays, because on a deployment that
approves accounts by hand a stranger cannot reach an active account with it — but a budget on the
form itself, applied **across the deployment** rather than per client, with exponential backoff on
repeated failures. That is this file.

Covers: the shipped defaults and their order against the per-address cap, the property the ticket
exists for (the budget is keyed on nothing, so a fresh address buys nothing), the route's `429` and
its wording that does not blame the caller's address, the ordering against the per-address cap (an
address already refused spends none of the shared budget), that an accepted submission is charged too
(so a run of valid forms cannot pass for free, unlike the per-address cap, which refunds successes),
the doubling wait and its cap, `0` on either figure, the guard's own bounds,
the `signup_global_storm` event and what it must never carry, that the ruled per-field answer is
still what the form says while the budget holds and says nothing once it is spent, and the docs and
catalogue entries that state the rules.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from buncha_ai import settings_catalog
from buncha_ai.admin import login_guard as guard
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User
from buncha_ai.notify import SignupGlobalStorm
from buncha_ai.notify.manager import NotificationManager

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
# Addresses for the unit-level checks. The route never sees these, and none of them matters to the
# budget — which is the property under test, not a detail of the fixtures.
ADDRESSES = [f"198.51.100.{n}" for n in range(1, 60)] + [f"203.0.113.{n}" for n in range(1, 60)]


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them afterwards (conftest zeroes the budget)."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


@pytest.fixture(autouse=True)
def _clean_guard():
    """The budget is one process-wide bucket, so every test starts with a full one."""
    guard.reset_login_guard()
    yield
    guard.reset_login_guard()


class Capture:
    """A notification provider that records everything it receives."""

    name = "capture"

    def __init__(self) -> None:
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


def _fresh_bus(monkeypatch) -> tuple[NotificationManager, Capture]:
    """A fresh bus wired as the process bus, so the guard's module-level emit() feeds it."""
    manager = NotificationManager()
    cap = Capture()
    manager.register(cap)
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", manager)
    return manager, cap


def _drain(bus: NotificationManager) -> int:
    """Deliver what the bus has queued (the polling loop is not running in a unit test)."""
    return asyncio.run(bus.drain())


def _storms(cap: Capture) -> list[SignupGlobalStorm]:
    return [e for e in cap.events if isinstance(e, SignupGlobalStorm)]


def _renew_global_cooldown() -> None:
    """Age the storm cooldown so the next over-budget attempt may notify again."""
    guard._signup_global_storm_emitted = time.monotonic() - guard._STORM_COOLDOWN_S - 1


def _exhaust(limit: int) -> None:
    """Spend the budget from as many distinct addresses as it takes."""
    for index in range(limit):
        assert guard.charge_signup_global(ADDRESSES[index]) is None


def _csrf(client: TestClient) -> str:
    """Fetch the sign-up page, which sets the CSRF cookie every form post must echo."""
    client.get("/signup")
    return client.cookies.get("lr_csrf") or ""


def _signup(client: TestClient, username: str, password: str = "pass-word-123",
            email: str | None = None, code: str = ""):
    """One sign-up submission against the real route, without following the success redirect."""
    return client.post(
        "/signup",
        data={"username": username, "password": password,
              "email": email if email is not None else f"{username}@example.com",
              "code": code, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _bad_signup(client: TestClient, username: str) -> int:
    """A submission that fails validation: refused, and charged like any other refusal (#290's rule)."""
    return _signup(client, username, password="short").status_code


def _rows(username: str) -> tuple[int, int]:
    """(accounts, pending requests) stored for one username."""
    from sqlmodel import select

    async def _go() -> tuple[int, int]:
        factory = get_session_factory()
        async with factory() as session:
            users = (await session.exec(
                select(User).where(User.username == username)
            )).all()
            pending = (await session.exec(
                select(PendingSignup).where(PendingSignup.username == username)
            )).all()
            return len(users), len(pending)

    return asyncio.run(_go())


def _sign_in_as_admin(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )


# --------------------------------------------------------------------------- shipped defaults
def test_the_budget_ships_on_and_is_looser_than_one_address_may_do():
    """A guard that ships `off` protects nobody — and a budget tighter than the address cap is a bug.

    The two figures are read together: `signup_ip_limit_per_min` says what one address may do, and
    this says what every address together may do. If the deployment figure were the smaller of the
    two, a single ordinary applicant would be refused by a control meant for a run, and the more
    addresses a deployment serves, the sooner that would happen.
    """
    fields = Settings.model_fields
    assert fields["signup_global_limit_per_min"].default == 30
    assert fields["signup_backoff_max_s"].default == 60
    assert fields["signup_ip_limit_per_min"].default < fields["signup_global_limit_per_min"].default


def test_both_figures_are_runtime_editable():
    """Closing the form during a harvest run cannot wait for a restart.

    #290's per-address figure is runtime-editable for this reason; the half an operator reaches for
    *during* a run has to be, or the only fast response is to restart the control plane.
    """
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    assert RUNTIME_SETTINGS["signup_global_limit_per_min"] == (int, 0, 100_000)
    assert RUNTIME_SETTINGS["signup_backoff_max_s"] == (int, 0, 3600)


def test_both_figures_are_labelled_helped_and_on_the_guard_card():
    """Every runtime setting needs a label and a help sentence, and belongs to exactly one card."""
    assert settings_catalog.SETTING_LABELS["signup_global_limit_per_min"]
    assert settings_catalog.SETTING_LABELS["signup_backoff_max_s"]
    for key in ("signup_global_limit_per_min", "signup_backoff_max_s"):
        assert len(settings_catalog.SETTING_MEANINGS[key]) > 80, key
        assert key in settings_catalog.SETTING_MEANINGS
    card = next(group for group in settings_catalog.ROUTING_GROUPS
                if "signup_ip_limit_per_min" in group[3])
    for key in ("signup_global_limit_per_min", "signup_backoff_max_s"):
        assert key in card[3], f"{key} is not on the '{card[0]}' card beside the figure it backs"


# --------------------------------------------------------------------------- the property the ticket exists for
def test_a_fresh_address_buys_nothing():
    """The whole reason the budget exists: it is keyed on nothing, so address rotation is worth zero.

    #290's cap is a per-address token bucket, which means an operator with a block of addresses has a
    budget per address. Six refusals from one address and six from six addresses are the same
    deployment-wide rate, and this is what makes them the same in the guard's arithmetic too.
    """
    with _settings(signup_global_limit_per_min=4, signup_backoff_max_s=60):
        _exhaust(4)  # four submissions, each from a different address
        # A fifth address that has never been seen is refused: the budget is not per address.
        assert guard.charge_signup_global("198.51.100.200") is not None
        assert guard.charge_signup_global(None) is not None  # not even an unreadable address is free


def test_the_route_refuses_and_does_not_blame_the_callers_address():
    """Over the budget the form answers `429` + `Retry-After`, and says "right now", not "your address".

    The wording is the finding of #452: an address-keyed answer would be wrong, because this caller's
    address is not what ran out. Same status and same header as the per-address refusal, so a client
    needs no new handling.
    """
    username = "budget-" + uuid.uuid4().hex[:8]
    with _settings(signup_global_limit_per_min=2):
        with TestClient(app) as c:
            assert _bad_signup(c, username + "-junk-1") == 422
            assert _bad_signup(c, username + "-junk-2") == 422
            refused = _signup(c, username + "-real")
            assert refused.status_code == 429
            assert "Too many sign-up attempts right now." in refused.text
            assert "from this address" not in refused.text
            assert int(refused.headers["retry-after"]) >= 1
            assert _rows(username + "-real") == (0, 0), "a budget-refused submission created a row"


def test_the_address_cap_answers_first_and_costs_the_budget_nothing():
    """The two lines are ordered, and the cheap one is charged first.

    An address the per-address cap has just refused is already braked. Letting its retries spend the
    shared budget as well would mean one noisy office could lock the form for every other applicant —
    which is the failure mode the shared budget is supposed to *price*, not cause.
    """
    username = "order-" + uuid.uuid4().hex[:8]
    with _settings(signup_ip_limit_per_min=1, signup_global_limit_per_min=50):
        with TestClient(app) as c:
            assert _bad_signup(c, username + "-junk") == 422  # drains the address bucket, and spends
            # one of the router's fifty tokens doing it
            for _ in range(4):
                refused = _signup(c, username + f"-real-{_}")
                assert refused.status_code == 429
                assert "Too many sign-up attempts from this address." in refused.text
    assert guard._signup_over_budget == [], "an address-level refusal found the budget empty"
    # Five submissions, one global token: the one submission the address cap let through. Losing more
    # would mean an office hammering the form could spend the deployment's budget while only ever being
    # answered by the per-address line.
    assert guard._signup_global_bucket is not None
    assert guard._signup_global_bucket.tokens > 48.5, (
        "address-level refusals spent the deployment's budget as well"
    )


def test_an_accepted_submission_costs_the_router_its_share():
    """The asymmetry with #290, tested from both ends so it cannot quietly become a refund again.

    An address gets its token back on success; the deployment does not, because an accepted submission
    is the expensive kind and a run of nothing-but-valid forms is exactly the Users-page flood this
    budget has to stop. So a small onboarding run fits inside the budget and a flood does not, and the
    figure has to be read as "submissions a minute the router will do this work for", not "refusals".
    """
    with _settings(signup_global_limit_per_min=4, signup_auto_approve=True):
        with TestClient(app) as c:
            for _ in range(4):
                name = "adopt-" + uuid.uuid4().hex[:8]
                assert _signup(c, name).status_code == 303, "a genuine applicant was throttled"
            flooded = _signup(c, "adopt-" + uuid.uuid4().hex[:8])
            assert flooded.status_code == 429, (
                "a run of accepted submissions spent none of the budget — it is refunding successes"
            )


def test_a_name_harvest_run_pays_for_every_probe():
    """The probe this ticket is about: asking "is this name taken?" is a *refusal*, so it costs.

    Sixteen probes of a name that exists each get the per-field answer the ruling kept, and each one
    spends a token of the deployment's budget, so the run stops paying after the budget is gone and
    the answers stop arriving with it. It creates nothing: a refusal is not spam on the Users page.
    """
    taken = "harvest-" + uuid.uuid4().hex[:8]
    with _settings(signup_global_limit_per_min=5, signup_auto_approve=True):
        with TestClient(app) as c:
            assert _signup(c, taken).status_code == 303  # creates the name, and spends one of the five
            statuses = [_signup(c, taken).status_code for _ in range(10)]
    assert statuses.count(422) == 4 and statuses.count(429) == 6, statuses
    assert _rows(taken) == (1, 0), "the harvest run created a second account or a request"


# --------------------------------------------------------------------------- the doubling wait
def test_the_wait_doubles_and_stops_at_the_cap():
    """#244's shape moved from a username to the deployment: 1 s, 2, 4, …, capped."""
    cap = 60
    assert [guard._signup_backoff_s(n, cap) for n in range(1, 8)] == [1, 2, 4, 8, 16, 32, 60]
    assert guard._signup_backoff_s(500, cap) == cap, "the cap must hold without counting to 2**500"
    assert guard._signup_backoff_s(0, cap) == 1  # defensive: never a negative exponent
    assert guard._signup_backoff_s(4, 0) == 0, "`0` means the wait does not grow"


def test_a_sustained_run_is_asked_to_wait_longer_each_time():
    """Measured through the charge, not just the helper: the promise a client actually gets."""
    with _settings(signup_global_limit_per_min=60, signup_backoff_max_s=60):
        _exhaust(60)
        waits = [guard.charge_signup_global(ADDRESSES[0]) or 0 for _ in range(9)]
    assert waits == sorted(waits), f"the announced wait went backwards: {waits}"
    assert waits[0] == 1 and waits[-1] == 60, waits


def test_the_refusal_is_notified_of_a_wait_rather_than_made_to_wait():
    """Deliberate, and worth a test: #244 holds the request, this one answers `429` instead.

    A per-username hold applies to one guessed account. A deployment-wide hold applies to every
    over-budget submission, so a flood at the form would become a flood of open connections held open
    by the router — a worse trade than the polite header. The brake is the budget itself.
    """
    with _settings(signup_global_limit_per_min=1, signup_backoff_max_s=60):
        guard.charge_signup_global(ADDRESSES[0])
        started = time.monotonic()
        assert guard.charge_signup_global(ADDRESSES[1]) is not None
        assert time.monotonic() - started < 0.5, "the router served the delay instead of announcing it"


def test_the_cap_zero_keeps_the_refusals_and_stops_them_growing():
    """`signup_backoff_max_s = 0` is not an off switch: over-budget attempts are still refused."""
    with _settings(signup_global_limit_per_min=2, signup_backoff_max_s=0):
        _exhaust(2)
        waits = [guard.charge_signup_global(ADDRESSES[0]) for _ in range(5)]
    assert all(w is not None and w >= 1 for w in waits), waits
    assert max(waits) - min(waits) <= 1, f"the wait grew although the cap is 0: {waits}"


def test_zero_budget_turns_this_half_off_and_leaves_the_other():
    """`0` is the only off, and it is scoped: the per-address cap still answers (#290 is untouched)."""
    with _settings(signup_global_limit_per_min=0, signup_ip_limit_per_min=1):
        for _ in range(200):
            assert guard.charge_signup_global(ADDRESSES[0]) is None
        assert guard._signup_global_bucket is None, "a disabled budget still allocated state"
        guard.charge_signup_address(ADDRESSES[2])
        assert guard.charge_signup_address(ADDRESSES[2]) is not None


def test_reset_gives_the_deployment_its_budget_back():
    """The reset is what an operator has between incidents; it must clear the shared bucket too.

    Worth pinning because this state is one module-level object rather than a keyed store, so a
    `clear()` written before #452 would silently leave the budget spent.
    """
    with _settings(signup_global_limit_per_min=1):
        guard.charge_signup_global(ADDRESSES[0])
        assert guard.charge_signup_global(ADDRESSES[1]) is not None
    guard.reset_login_guard()
    with _settings(signup_global_limit_per_min=1):
        assert guard.charge_signup_global(ADDRESSES[2]) is None


def test_a_flood_cannot_grow_the_budget_store():
    """Over-budget stamps exist to size a wait, so the guard keeps a bounded handful of them."""
    with _settings(signup_global_limit_per_min=1, signup_backoff_max_s=60):
        guard.charge_signup_global(ADDRESSES[0])
        for _ in range(2_000):
            guard.charge_signup_global(ADDRESSES[0])
    assert len(guard._signup_over_budget) == guard._MAX_OVER_KEPT


# --------------------------------------------------------------------------- what it reports
def test_a_spent_budget_reports_once_per_cooldown(monkeypatch):
    """One event for a sustained run, carrying the count and the budget it outran."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_global_limit_per_min=2, signup_backoff_max_s=60):
        for address in ADDRESSES[:8]:  # spread across addresses, as the real run would be
            guard.charge_signup_global(address)
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 1, "a sustained run notified on every attempt"
    # The notification fires on the attempt that first found the budget empty, not when the run stops:
    # an operator wants to hear about a harvest run while it is running.
    assert events[0].over_budget == 1
    assert events[0].limit_per_min == 2
    assert events[0].window_s == int(guard._SIGNUP_GLOBAL_WINDOW_S)
    assert events[0].event_name == "signup_global_storm"
    assert "2/min" in events[0].headline()


def test_a_renewed_run_reports_the_count_it_has_reached(monkeypatch):
    """The cooldown renews, and the second event says more than the first."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_global_limit_per_min=1, signup_backoff_max_s=60):
        guard.charge_signup_global(ADDRESSES[0])  # allowed
        for address in ADDRESSES[1:5]:
            guard.charge_signup_global(address)
        _renew_global_cooldown()
        for address in ADDRESSES[5:9]:
            guard.charge_signup_global(address)
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 2, "the cooldown did not renew, or a renewed run notified twice"
    assert events[1].over_budget > events[0].over_budget


def test_the_event_carries_no_submitted_field(monkeypatch):
    """A notification channel is not somewhere to put other people's account details (#290's rule)."""
    bus, cap = _fresh_bus(monkeypatch)
    username = "leaky-" + uuid.uuid4().hex[:8]
    with _settings(signup_global_limit_per_min=2):  # two submissions' worth, then the third is refused
        with TestClient(app) as c:
            assert _signup(c, username).status_code == 303
            assert _bad_signup(c, username + "-junk") == 422  # drains the budget
            refused = _signup(c, username + "-2", email="applicant@example.invalid", code="SECRET123")
            assert refused.status_code == 429
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 1
    blob = str(events[0].payload()) + events[0].headline()
    for leaked in (username, username + "-2", "applicant@example.invalid", "SECRET123", "pass-word-123"):
        assert leaked not in blob, f"the event leaked {leaked!r}"
    assert set(events[0].payload()) == {"over_budget", "limit_per_min", "window_s", "saturated"}


def test_the_event_is_not_a_map_of_who_tripped_it(monkeypatch):
    """The address that noticed an empty budget is not the run — so it is not in the event.

    `signup_storm` names an address because that address *is* the finding. Here the finding is the
    opposite, and putting the tripping address on a notification channel would suggest an operator
    should block it. The log line carries it for whoever is debugging.
    """
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_global_limit_per_min=1):
        guard.charge_signup_global("192.0.2.77")
        guard.charge_signup_global("192.0.2.77")
    _drain(bus)
    payload = _storms(cap)[0].payload()
    assert "192.0.2.77" not in str(payload), payload
    assert "address" not in payload


def test_a_saturated_count_is_reported_as_a_floor(monkeypatch):
    """Saturating the store must not let the event claim an exact total it stopped counting."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_global_limit_per_min=1, signup_backoff_max_s=60):
        guard.charge_signup_global(ADDRESSES[0])
        for _ in range(guard._MAX_OVER_KEPT + 20):
            guard.charge_signup_global(ADDRESSES[0])
        _renew_global_cooldown()
        guard.charge_signup_global(ADDRESSES[0])
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 2, "the second notification is the saturated one"
    assert events[0].saturated is False
    assert events[1].saturated is True
    assert events[1].headline().startswith(f"{guard._MAX_OVER_KEPT}+")


def test_the_event_has_no_switch_of_its_own():
    """The budget's own `0` is the only off, so a guard cannot silence its own warning (#290's rule)."""
    from buncha_ai.notify.manager import _EVENT_FLAGS

    assert "signup_global_storm" not in _EVENT_FLAGS
    assert not hasattr(Settings, "notify_signup_global_storm_enabled")


# --------------------------------------------------------------------------- the ruled half stays ruled
def test_the_form_still_names_the_field_while_the_budget_holds():
    """#452's ruling keeps the per-field answer, so a change that "helpfully" blurs it is a reversal.

    The maintainer's reasoning: on a deployment that approves accounts by hand — the default — a
    stranger cannot reach an active account with this answer, and an applicant who mistyped their own
    name gets the message that tells them which field to fix. The control is the budget, not the
    wording, so the wording is pinned here rather than left to drift.
    """
    username = "ruled-" + uuid.uuid4().hex[:8]
    with _settings(signup_global_limit_per_min=30, signup_auto_approve=True):
        with TestClient(app) as c:
            assert _signup(c, username).status_code == 303
            again = _signup(c, username, email="other@example.com")
            assert again.status_code == 422
            assert "That username is already taken." in again.text
            assert "already registered" not in again.text  # it names the field that collided


def test_a_spent_budget_stops_answering_the_question_at_all():
    """Once the budget is gone the oracle is silent: `429`, and no field named.

    This is what the ticket means by bounding the answer — the run does not get a vaguer reply, it
    gets no reply about names, at a rate the router controls.
    """
    username = "silent-" + uuid.uuid4().hex[:8]
    with _settings(signup_global_limit_per_min=2, signup_auto_approve=True):
        with TestClient(app) as c:
            assert _signup(c, username).status_code == 303
            assert _bad_signup(c, username + "-junk") == 422  # the last token, and nothing is refunded
            refused = _signup(c, username, email="other@example.com")
            assert refused.status_code == 429
            assert "already taken" not in refused.text
            assert "already registered" not in refused.text


def test_a_refused_submission_did_no_work():
    """Over the budget the route must not hash a password or ask a mail server anything (#290's order).

    The charge lands before validation because validation is the expensive part: an MX lookup, two
    uniqueness queries, and an argon2 hash. The half that runs before any of it is shared by both
    lines of the throttle, so this is the same promise for the budget as for the address cap.
    """
    from buncha_ai import email_validation
    from buncha_ai.admin import web

    username = "quiet-" + uuid.uuid4().hex[:8]
    hashed: list[str] = []
    looked_up: list[str] = []
    real_hash = web.hash_password_async
    real_mx = email_validation.check_email_deliverability

    async def _counting_hash(password: str) -> str:
        hashed.append(password)
        return await real_hash(password)

    async def _counting_mx(email: str) -> str:
        looked_up.append(email)
        return email_validation.DELIVERABLE

    web.hash_password_async = _counting_hash  # type: ignore[assignment]
    email_validation.check_email_deliverability = _counting_mx  # type: ignore[assignment]
    try:
        with _settings(signup_global_limit_per_min=1, email_check_deliverability=True):
            with TestClient(app) as c:
                assert _bad_signup(c, username + "-junk") == 422  # drains the single token
                hashed.clear()
                looked_up.clear()
                refused = _signup(c, username + "-real", email="someone@example.invalid")
                assert refused.status_code == 429
    finally:
        web.hash_password_async = real_hash  # type: ignore[assignment]
        email_validation.check_email_deliverability = real_mx

    assert hashed == [], "a budget-refused submission still paid the argon2 hash"
    assert looked_up == [], "a budget-refused submission still asked a mail server about the address"


# --------------------------------------------------------------------------- what the docs promise
def test_the_documented_rules_match_the_code():
    """`docs/security.md`, `docs/deployment.md`, `docs/settings.md`, `docs/admin-api.md`,
    `docs/authentication.md` and `.env.example` state these rules to operators, so a stale sentence
    is a stale promise (#109)."""
    root = Path(__file__).resolve().parents[1]

    security = (root / "docs" / "security.md").read_text()
    anchor = "### The second line is the whole router's (#452)"
    section = security.split(anchor)[1].split("### The MCP port")[0]
    prose = " ".join(section.split())  # the guide is wrapped, so compare it unwrapped
    assert "The wait is announced, never served" in prose
    assert "Every submission costs, including the accepted one" in prose
    assert "signup_global_storm" in prose
    assert "Neither event carries a submitted field" in prose

    rows = {line.split("|")[1].strip(): line for line in security.splitlines()
            if line.startswith("| `signup_")}
    assert rows["`signup_global_limit_per_min`"].split("|")[2].strip() == "`30`"
    assert rows["`signup_backoff_max_s`"].split("|")[2].strip() == "`60`"

    deployment = (root / "docs" / "deployment.md").read_text()
    for name, default in (("BUNCHA_AI_SIGNUP_GLOBAL_LIMIT_PER_MIN", "`30`"),
                          ("BUNCHA_AI_SIGNUP_BACKOFF_MAX_S", "`60`")):
        row = next(line for line in deployment.splitlines() if line.startswith(f"| `{name}`"))
        assert default in row and "#452" in row, name

    env = (root / ".env.example").read_text()
    assert "BUNCHA_AI_SIGNUP_GLOBAL_LIMIT_PER_MIN=30" in env
    assert "BUNCHA_AI_SIGNUP_BACKOFF_MAX_S=60" in env

    admin_api = (root / "docs" / "admin-api.md").read_text()
    assert "Nor is `signup_global_storm` (#452)" in admin_api

    auth = (root / "docs" / "authentication.md").read_text()
    assert "Username enumeration through the sign-up form (#290 → decided on #452)" in auth

    guard_doc = (root / "packages" / "router" / "src" / "buncha_ai" / "admin" / "login_guard.py").read_text()
    doc = guard_doc.split('"""')[1]
    assert "A sign-up budget for the deployment" in doc
    assert "signup_global_limit_per_min" in doc
