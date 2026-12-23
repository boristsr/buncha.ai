"""#290: the sign-up form is throttled per source address.

Sign-up is the router's other unauthenticated surface, and unlike sign-in it is a *write* path: with
`allow_public_signup` on an accepted submission creates an account row immediately, and with it off it
creates a pending approval request. Invite-code guessing was never the threat (~2^60 combinations), so
what this bounds is volume — one address filling the Users page with approval requests or, with
auto-approval, the user table. It reuses #244's token bucket rather than inventing a second limiter,
with its own figure so the two surfaces tune apart.

Covers: the shipped default and its separation from the sign-in cap, the bucket itself (charge, refuse,
refund, no banking credit, unknown address, reset), the wiring on `POST /signup` (charged before the
work a submission triggers, `429` + `Retry-After`, successes refunded so an office behind one exit is
never punished, a refused submission creating nothing, invalid submissions still costing), the
`signup_storm` event carrying address and count and none of the submitted fields, its cooldown, the
bound on stored refusals so a flood cannot grow the guard, `0` turning it off, the knob being
runtime-editable and grouped on the Settings page, and the docs that state the rules.

Username enumeration through the form is **not** answered here in the sense of making the response
identical: the maintainer ruled on 2026-12-13 (#452) that the per-field message stays, and that the
throttle in front of it is what bounds the question's reach. One test below pins that message, so
changing it has to be a deliberate edit here, and `tests/test_signup_global_budget.py` covers the
budget half of that ruling.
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
from structlog.testing import capture_logs

from buncha_ai import email_validation
from buncha_ai.admin import login_guard as guard
from buncha_ai.admin import web
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User
from buncha_ai.notify import SignupStorm
from buncha_ai.notify.manager import NotificationManager

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
ADDRESS = "203.0.113.9"  # unit-level bucket tests use an address the route never sees


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them afterwards (conftest zeroes the cap)."""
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
    """Buckets are process-local and every test client presents the same address, so start empty."""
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


def _storms(cap: Capture) -> list[SignupStorm]:
    return [e for e in cap.events if isinstance(e, SignupStorm)]


def _renew_cooldown(address: str) -> None:
    """Age this address's storm cooldown so the next refusal may notify again."""
    guard._signup_storm_emitted[address] = time.monotonic() - guard._STORM_COOLDOWN_S - 1


def _csrf(client: TestClient) -> str:
    """Fetch the sign-up page, which sets the CSRF cookie every form post must echo."""
    client.get("/signup")
    return client.cookies.get("lr_csrf") or ""


def _signup(client: TestClient, username: str, password: str = "pass-word-123",
            email: str | None = None, code: str = ""):
    """One sign-up submission against the real route, without following the success redirect.

    An address is required by the form, so it defaults to one derived from the username; callers that
    want to check what leaks pass their own.
    """
    return client.post(
        "/signup",
        data={"username": username, "password": password,
              "email": email if email is not None else f"{username}@example.com",
              "code": code, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _bad_signup(client: TestClient, username: str) -> int:
    """A submission that fails validation: refused, and charged like any other refusal (#290)."""
    return _signup(client, username, password="short").status_code


def _sign_in_as_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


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


# --------------------------------------------------------------------------- shipped defaults
def test_the_cap_ships_on_and_is_much_tighter_than_sign_ins():
    """A guard that ships `off` protects nobody, and sign-up needs no 60 attempts a minute.

    The *relative* figure is the decision: 60/min suits a person retrying a password, while a human
    applying for an account does not submit 60 forms a minute.
    """
    fields = Settings.model_fields
    assert fields["signup_ip_limit_per_min"].default == 6
    assert fields["login_ip_limit_per_min"].default > fields["signup_ip_limit_per_min"].default


def test_the_knob_is_runtime_editable_labelled_and_helped():
    """Tightening during a spam run must not need a restart, and the page must describe the knob."""
    from buncha_ai.settings_catalog import SETTING_LABELS, SETTING_MEANINGS
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    assert "signup_ip_limit_per_min" in RUNTIME_SETTINGS
    assert RUNTIME_SETTINGS["signup_ip_limit_per_min"] == (int, 0, 100_000)
    assert "signup_ip_limit_per_min" in SETTING_LABELS
    help_text = SETTING_MEANINGS["signup_ip_limit_per_min"]
    assert "429" in help_text and "Retry-After" in help_text
    assert "token back" in help_text  # the refund, which is what keeps an office exit safe
    assert "no identity exists yet" in help_text  # why the cap is per address, not per username


def test_the_page_puts_it_in_the_security_card_not_the_catch_all():
    """It belongs beside the sign-in guard, and the "Other" catch-all must stay empty by default.

    The Account signup card renders booleans only (its template hardcodes a true/false select), so an
    integer cap cannot live there even though it is about signup.
    """
    with TestClient(app) as c:
        _sign_in_as_admin(c)
        page = c.get("/settings").text
        assert 'name="signup_ip_limit_per_min"' in page
        card = page.split("<h2>Sign-in &amp; sign-up guards</h2>")[1].split("</section>")[0]
        assert 'name="signup_ip_limit_per_min"' in card
        assert 'name="login_ip_limit_per_min"' in card
        assert "<h2>Other</h2>" not in page


def test_a_settings_edit_changes_the_cap_without_a_restart():
    """The guard reads the setting per call, like the login cap does (#244's decision)."""
    with _settings(signup_ip_limit_per_min=100):
        assert guard.charge_signup_address(ADDRESS) is None
    with _settings(signup_ip_limit_per_min=1):
        assert guard.charge_signup_address(ADDRESS) is None
        assert guard.charge_signup_address(ADDRESS) is not None


def test_zero_turns_the_cap_and_its_event_off(monkeypatch):
    """`0` means no bucket, no log line, no storm event: the figure is the only switch this guard has."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_ip_limit_per_min=0), capture_logs() as logs:
        for _ in range(50):
            assert guard.charge_signup_address(ADDRESS) is None
    _drain(bus)
    assert not [line for line in logs if line["event"] == "signup_ip_capped"]
    assert _storms(cap) == []
    assert guard.signup_refusal_rows() == []


def test_the_guard_s_log_lines_survive_an_app_start():
    """The guard fetches its logger per call, so its lines stay readable to `capture_logs()`.

    `configure_logging()` caches bound loggers and the app's lifespan calls it on every start, so a
    module-level logger handle keeps the processor chain from its first use — which made an earlier
    module's app start hide the guard's lines from a later module's capture, and turned #244's log
    assertion into a file-order coin flip once #290 added a second surface to the same module.
    """
    with TestClient(app):  # the lifespan reconfigures structlog, as in production
        with _settings(signup_ip_limit_per_min=1), capture_logs() as logs:
            guard.charge_signup_address(ADDRESS)
            guard.charge_signup_address(ADDRESS)
    capped = [line for line in logs if line["event"] == "signup_ip_capped"]
    assert capped and capped[0]["ip"] == ADDRESS and capped[0]["limit"] == 1


# --------------------------------------------------------------------------- the bucket itself
def test_the_first_submissions_pass_and_the_next_is_refused_with_a_wait():
    with _settings(signup_ip_limit_per_min=3):
        for _ in range(3):
            assert guard.charge_signup_address(ADDRESS) is None
        retry_after = guard.charge_signup_address(ADDRESS)
        assert retry_after is not None and 0 < retry_after <= 60
        assert retry_after <= 60 // 3 + 1  # one token's refill at this rate, not a minute


def test_a_refund_restores_capacity_but_cannot_bank_credit():
    """Success gives the token back; that must not let working submissions hoard a flood's worth."""
    with _settings(signup_ip_limit_per_min=2):
        assert guard.charge_signup_address(ADDRESS) is None
        assert guard.charge_signup_address(ADDRESS) is None
        for _ in range(4):  # more refunds than there are tokens to give back
            guard.refund_signup_address(ADDRESS)
        # Exactly the capacity is available again — no credit banked from the extra refunds.
        assert guard.charge_signup_address(ADDRESS) is None
        assert guard.charge_signup_address(ADDRESS) is None
        assert guard.charge_signup_address(ADDRESS) is not None


def test_sign_up_and_sign_in_have_separate_buckets():
    """One figure per surface: spamming the form must not spend an office's sign-in budget."""
    with _settings(signup_ip_limit_per_min=1, login_ip_limit_per_min=5):
        assert guard.charge_signup_address(ADDRESS) is None
        assert guard.charge_signup_address(ADDRESS) is not None
        assert guard.charge_login_address(ADDRESS) is None  # the sign-in bucket is untouched


def test_an_address_the_router_cannot_read_shares_one_bucket():
    """Failing open would hand an unlimited bucket to anyone presenting no readable address."""
    with _settings(signup_ip_limit_per_min=1):
        assert guard.charge_signup_address(None) is None
        assert guard.charge_signup_address(None) is not None
    assert guard.signup_refusal_rows() == [("unknown", 1)]


def test_reset_clears_the_sign_up_state_too():
    """`reset_login_guard()` is the test hook; a stale bucket would make tests order-dependent."""
    with _settings(signup_ip_limit_per_min=1):
        guard.charge_signup_address(ADDRESS)
        assert guard.charge_signup_address(ADDRESS) is not None
    guard.reset_login_guard()
    assert guard.signup_refusal_rows() == []
    with _settings(signup_ip_limit_per_min=1):
        assert guard.charge_signup_address(ADDRESS) is None


# --------------------------------------------------------------------------- on the route
def test_volume_past_the_cap_is_answered_429_with_retry_after():
    """The headline behaviour: the form refuses volume and says how long to wait.

    Refusals are what drain the bucket (a success refunds), so the run here is rejected submissions
    followed by a genuine one — which is also the shape of a real spam run.
    """
    username = "capped-" + uuid.uuid4().hex[:8]
    with _settings(signup_ip_limit_per_min=2):
        with TestClient(app) as c:
            assert _bad_signup(c, username + "-junk-1") == 422
            assert _bad_signup(c, username + "-junk-2") == 422
            refused = _signup(c, username + "-real")
            assert refused.status_code == 429
            assert "Too many sign-up attempts from this address" in refused.text
            assert int(refused.headers["retry-after"]) >= 1
            assert _rows(username + "-real") == (0, 0), "a throttled submission created a row"


def test_a_successful_sign_up_never_hits_the_cap():
    """Several genuine applicants behind one office exit are the case the refund exists for."""
    with _settings(signup_ip_limit_per_min=2):
        with TestClient(app) as c:
            for _ in range(8):
                name = "office-" + uuid.uuid4().hex[:8]
                assert _signup(c, name).status_code == 303, "a genuine applicant was throttled"


def test_a_throttled_submission_costs_no_work_at_all():
    """Over the cap the route must not hash a password or ask a mail server anything (#290's order).

    The charge lands before validation precisely because validation is the expensive part: an MX
    lookup, uniqueness queries, and an argon2 hash.
    """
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
        with _settings(signup_ip_limit_per_min=1, email_check_deliverability=True):
            with TestClient(app) as c:
                assert _bad_signup(c, username + "-junk") == 422  # drains the single token
                # A rejected form still reaches the MX lookup (it runs whatever else failed), so only
                # what happens *after* the cap matters here.
                hashed.clear()
                looked_up.clear()
                refused = _signup(c, username + "-real", email="someone@example.invalid")
                assert refused.status_code == 429
    finally:
        web.hash_password_async = real_hash  # type: ignore[assignment]
        email_validation.check_email_deliverability = real_mx

    assert hashed == [], "a throttled submission still paid the argon2 hash"
    assert looked_up == [], "a throttled submission still asked a mail server about the address"


def test_a_flood_of_invalid_submissions_is_also_bounded():
    """A rejected form still costs its token, so guessing invite codes cannot run free either."""
    with _settings(signup_ip_limit_per_min=3):
        with TestClient(app) as c:
            statuses = [_bad_signup(c, "ab") for _ in range(6)]
    assert statuses.count(422) == 3 and statuses.count(429) == 3, statuses


def test_the_refused_answer_echoes_no_code_and_leaks_no_existence_answer():
    """The 429 is about the address: no invite code redisplay, no hint about the username."""
    taken = "shown-" + uuid.uuid4().hex[:8]
    with _settings(signup_ip_limit_per_min=1):
        with TestClient(app) as c:
            assert _signup(c, taken).status_code == 303
            assert _bad_signup(c, taken + "-junk") == 422  # drains the token
            refused = _signup(c, taken, email="applicant@example.invalid", code="SECRET123")
            assert refused.status_code == 429
            assert "SECRET123" not in refused.text
            assert "applicant@example.invalid" not in refused.text
            assert "already taken" not in refused.text
            assert taken in refused.text  # the name is redisplayed so a real applicant can retry


# --------------------------------------------------------------------------- the event
def test_reaching_the_cap_notifies_once_for_that_address(monkeypatch):
    """`signup_storm` is the operator's signal, on the same per-target cooldown as `login_storm`."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_ip_limit_per_min=1):
        for _ in range(4):
            guard.charge_signup_address(ADDRESS)
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 1, "one address hitting the cap notified more than once"
    assert events[0].address == ADDRESS
    assert events[0].refusals == 1  # the refusal that crossed the cap is what fires it
    assert events[0].window_s == 900
    assert ADDRESS in events[0].headline()
    assert events[0].event_name == "signup_storm"


def test_a_sustained_run_reports_its_growing_count_when_the_cooldown_renews(monkeypatch):
    """One notification per cooldown, but the count behind it keeps accumulating inside the window."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_ip_limit_per_min=1):
        guard.charge_signup_address(ADDRESS)  # the first submission is allowed
        for _ in range(9):
            guard.charge_signup_address(ADDRESS)
        _renew_cooldown(ADDRESS)
        for _ in range(5):
            guard.charge_signup_address(ADDRESS)
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 2, "the cooldown did not renew, or a renewed run notified twice"
    assert events[0].refusals == 1, "the first event fires on the refusal that crossed the cap"
    assert events[1].refusals == 10, (
        "the renewed event reports the refusals counted when it fired, not the run's total so far"
    )
    assert guard.signup_refusal_rows() == [(ADDRESS, 14)]  # 14 refusals in the window overall


def test_the_event_never_carries_what_was_submitted(monkeypatch):
    """A notification channel is not somewhere to put other people's account details."""
    bus, cap = _fresh_bus(monkeypatch)
    username = "leaky-" + uuid.uuid4().hex[:8]
    with _settings(signup_ip_limit_per_min=1):
        with TestClient(app) as c:
            assert _signup(c, username).status_code == 303
            assert _bad_signup(c, username + "-junk") == 422  # drains the token
            refused = _signup(c, username + "-2", email="applicant@example.invalid", code="SECRET123")
            assert refused.status_code == 429
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 1
    blob = str(events[0].payload()) + events[0].headline()
    for leaked in (username, username + "-2", "applicant@example.invalid", "SECRET123", "pass-word-123"):
        assert leaked not in blob, f"the event leaked {leaked!r}"
    assert set(events[0].payload()) == {"address", "refusals", "window_s", "saturated"}


def test_the_event_has_no_switch_of_its_own():
    """Deliberate: the cap's own `0` is the only off, so a guard cannot silence its own warning.

    A per-event flag would have been a second new setting on a ticket whose whole surface is one
    number (#290), and `login_storm`'s flag is what this ticket was asked not to copy.
    """
    from buncha_ai.notify.manager import _EVENT_FLAGS

    assert "signup_storm" not in _EVENT_FLAGS
    assert not hasattr(Settings, "notify_signup_storm_enabled")


def test_a_flood_cannot_grow_the_guard():
    """Refused sign-ups pay no delay, unlike failed sign-ins, so the stamp store needs its own bound.

    Without `_MAX_REFUSALS_KEPT` a 2 000-request minute from one address would leave 1 999 timestamps
    per address, times up to 4 096 addresses, inside the module that promises to stay bounded.
    """
    with _settings(signup_ip_limit_per_min=1):
        for _ in range(2_000):
            guard.charge_signup_address(ADDRESS)
    assert len(guard._signup_refusals[ADDRESS]) == guard._MAX_REFUSALS_KEPT
    assert guard.signup_refusal_rows() == [(ADDRESS, guard._MAX_REFUSALS_KEPT)]


def test_a_saturated_count_is_reported_as_a_floor(monkeypatch):
    """Saturating the store must not let the event claim an exact total it stopped counting."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(signup_ip_limit_per_min=1):
        guard.charge_signup_address(ADDRESS)
        for _ in range(guard._MAX_REFUSALS_KEPT + 20):  # saturate the store
            guard.charge_signup_address(ADDRESS)
        _renew_cooldown(ADDRESS)  # the next refusal is the second notification
        guard.charge_signup_address(ADDRESS)
    _drain(bus)

    events = _storms(cap)
    assert len(events) == 2, "the second notification is the saturated one"
    assert events[0].saturated is False
    assert events[1].saturated is True
    assert events[1].headline().startswith(f"{guard._MAX_REFUSALS_KEPT}+")
    assert events[1].payload()["saturated"] is True


# --------------------------------------------------------------------------- what stays open
def test_the_form_still_answers_for_a_taken_username():
    """Pins the *known open* question on #290, not a decided behaviour.

    Enumeration through sign-up is answered by the throttle, not by the wording: #452's ruling on
    2026-12-13 keeps this message, because on a deployment that approves accounts by hand — the default
    — a stranger cannot reach an active account with it. This assertion exists so that changing it is a
    deliberate edit here, with the ruling's reasoning, rather than a silent divergence from the login
    path's generic answer (#261), and so that the budget added beside it reads as the control.
    """
    username = "taken-" + uuid.uuid4().hex[:8]
    with _settings(signup_auto_approve=True):  # creates an account, so the name really is taken
        with TestClient(app) as c:
            assert _signup(c, username).status_code == 303
            again = _signup(c, username)
        assert again.status_code == 422
        assert "That username is already taken." in again.text


# --------------------------------------------------------------------------- what the docs promise
def test_the_documented_rules_match_the_code():
    """`docs/security.md` §4, `docs/deployment.md`, `docs/admin-api.md`, `docs/authentication.md` and
    `.env.example` state these rules to operators, so a stale sentence is a stale promise (#109)."""
    root = Path(__file__).resolve().parents[1]

    security = (root / "docs" / "security.md").read_text()
    section = security.split(
        "### Sign-up submissions are throttled twice (#290, #452)"
    )[1].split("### The MCP port")[0]
    prose = " ".join(section.split())  # the guide is wrapped, so compare it unwrapped
    row = next(line for line in section.splitlines() if line.startswith("| `signup_ip_limit_per_min`"))
    assert row.split("|")[2].strip() == "`6`"
    assert "Charged before the form is validated" in prose
    assert "A successful submission gets its token back" in prose
    assert "429` with `Retry-After" in prose
    assert "never the submitted username, email or invite code" in prose
    assert "no per-event switch" in prose
    assert "absent from the Users page" in prose
    assert "Username enumeration through sign-up" in security  # the ruled answer, in §4 too

    deployment = (root / "docs" / "deployment.md").read_text()
    env_row = next(line for line in deployment.splitlines()
                   if line.startswith("| `BUNCHA_AI_SIGNUP_IP_LIMIT_PER_MIN`"))
    assert "`6`" in env_row and "#290" in env_row
    # The signpost sentence, restated (#290 added no field; #352's two shadow knobs moved the pair
    # from (112, 89) to (114, 91), #353's interface language to (115, 92), #344's eviction shadow to
    # (116, 93), #334's pre-warm switch with its three tuning knobs to (120, 97), #315's shared-backlog
    # kill switch to (121, 98), #400's model-swap quiet period to (123, 100), and #413's three
    # benchmark-job knobs to (126, 103), and #381 Phase 1's rotation-lease kill switch to (127, 104),
    # and #432's tunneled head-wait knob to (128, 105), and #439's enforcement switch with the two
    # knobs that price a hold to (131, 108), and #441's residency grace to (132, 109), and #478's model
    # lease — the rename plus the ceiling it never had — to (134, 110), and #480's slice replies
    # with their floor to (136, 112), and #494 back to (135, 111) by retiring
    # `fleet_wide_queue_enabled`, and #342's per-key waiting bound back to (136, 112), and SPEC-R1
    # (#393 comment 14939) back to (135, 111) by retiring the per-machine waiting cap
    # `queue_per_server_factor` — and #355's chain-reconstructability shadow back to (136, 112), one
    # field defaulting on like the other shadows — and #475's start-vs-wait shadow to (137, 113), the
    # same shape again: one records-only field, default on — and #355's acting chain re-home to
    # (138, 114), one field defaulting on that **does** move traffic, which is also why it is the one
    # control on its card that is not in the Advanced tier — and #513's queue rank displacement to
    # (139, 115), the same shape again: one field defaulting on that moves traffic, on the queueing
    # card rather than in the Advanced tier — and #632's borrower residency cap to (140, 116), one field
    # defaulting on that moves traffic, in the Advanced tier on the residency card — and #664 back to
    # (139, 115), by retiring the residency slice's reply cap rather than adding a field: the yield is an
    # AND of the window and the floor now, so the cap ends nothing, and like the two retirements before it
    # a stored row is read at boot and logged rather than kept as a setting — which is what
    # `test_docs_currency.py` derives). #716's `db_vacuum_interval_s` returns the pair to (140, 116):
    # one runtime field on the retention card, the cadence the database file is rewritten on — and
    # #452's sign-up budget with its delay cap to (142, 118): two runtime fields on the sign-in card,
    # the card #290's per-address figure already sits on, and neither of them a posture control — and
    # #793's key-lookup cap to (143, 119): one runtime field on the same card, the bound on the
    # paste-a-key identify door, charged per account rather than per address because the door is
    # authenticated. #668 moves only the first number, to (144, 119): the retired name of the residency
    # reply minimum stays a field so startup can fold a stored value into the new key, and a field that
    # no write may name and no card shows is boot-only by this file's counting — the same shape as #478's
    # quiet-period name, which is why the runtime count is unchanged. #714 moves both, to (145, 120):
    # the machine owner's residency grace is one more runtime field on the residency card, because the
    # ruling requires the number to be tweakable from the Settings page and not only from the environment.
    # #616 moves both again, to (146, 121): one runtime field on the queueing card, the ceiling over a
    # request's whole life that its wait ceiling never bounded — runtime because the ruling's whole point
    # is that the router's backstop is calibrated against what clients actually wait for, which is an
    # operator's question, not a boot-time one. #381 moves both again, to (147, 122): one runtime
    # field on the warm-handoff card, the switch that lets the start-vs-wait measurement decide a
    # candidate the rotation cooldown would have passed over — runtime because the ruling is that a
    # deployment decides that, per deployment, and a knob only worth that name is one you can put
    # back from the page.
    # #954 moves both again, to (148, 123): one runtime field on the guards card, the bound on the
    # three doors that ask a signed-in account for its password again. Runtime because an operator
    # has to be able to tighten it during an incident and put it back without a restart, the same
    # reason the four figures above are runtime.
    assert "Of the 151 settings fields, 126 are runtime-editable" in deployment

    admin_api = (root / "docs" / "admin-api.md").read_text()
    assert "signup_ip_limit_per_min" in admin_api
    assert "Several events have no switch of their own: `signup_storm` (#290)" in admin_api

    auth = (root / "docs" / "authentication.md").read_text()
    open_section = auth.split("## 7. What is not decided yet")[1]
    assert "Username enumeration through the sign-up form (#290 → decided on #452)" in open_section
    assert "still open)" not in open_section  # #452 answered the one item here that said so
    assert "whether sign-up gets the same treatment" not in open_section  # it does now

    env = (root / ".env.example").read_text()
    assert "BUNCHA_AI_SIGNUP_IP_LIMIT_PER_MIN=6" in env

    guard_doc = (root / "packages" / "router" / "src" / "buncha_ai" / "admin" / "login_guard.py").read_text()
    assert "#290 sign-up" in guard_doc.split('"""')[1]

    web_doc = (root / "packages" / "router" / "src" / "buncha_ai" / "admin" / "web.py").read_text()
    assert "Signup is untouched" not in web_doc, "the login docstring still claims sign-up is unguarded"
