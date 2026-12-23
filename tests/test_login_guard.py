"""#244: the failed-sign-in guard on the admin panel.

The panel is the control plane, so a guessed password is the whole compromise. Covers the guard
module (`admin/login_guard.py`) — the per-username delay, the per-address bucket, the visibility
snapshot, the admin reset, and the `login_storm` event — and its wiring on `POST /login` and the
Users page. Sign-up is bounded by this module's bucket too, with its own figure (#290); that surface is
asserted in `tests/test_signup_throttle.py`.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import statistics
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import security
from buncha_ai.admin import login_guard as guard
from buncha_ai.admin import web
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.notify import LoginStorm
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password

# Long set (#354): 13.4 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them afterwards (conftest zeroes the address cap)."""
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
    """Counters and buckets are process-local, so every test starts and ends from an empty guard."""
    guard.reset_login_guard()
    yield
    guard.reset_login_guard()


def _flash_error(html: str) -> str:
    """The rendered error paragraph — the part of the page that could leak an existence answer."""
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _csrf(client: TestClient) -> str:
    """Fetch the sign-in page, which sets the CSRF cookie every form post must echo."""
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _attempt(client: TestClient, username: str, password: str):
    """One sign-in attempt against the real route, without following the success redirect."""
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _login(client: TestClient) -> None:
    assert _attempt(client, ADMIN_USER, ADMIN_PASS).status_code == 303


def _account(username: str, password: str) -> int:
    """A real account row for a sign-in test, hashed the way the route verifies (#261's cost)."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            user = User(username=username, password_hash=hash_password(password), is_active=True)
            s.add(user)
            await s.commit()
            await s.refresh(user)
            return user.id

    return asyncio.run(_go())


def _drop(username: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for user in (await s.exec(select(User).where(User.username == username))).all():
                await s.delete(user)
            await s.commit()

    asyncio.run(_go())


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


# --------------------------------------------------------------------------- shipped defaults
def test_the_guard_ships_on_in_both_halves():
    """A guard that ships off protects nobody (#244's decision), so both controls have a default.

    Asserted from the field defaults: conftest zeroes the address cap so the suite, which presents
    one address, cannot throttle itself.
    """
    fields = Settings.model_fields
    assert fields["login_fail_window_s"].default > 0
    assert fields["login_backoff_max_s"].default > 0
    assert fields["login_ip_limit_per_min"].default > 0
    # The recorded decision is that the delay starts at the *fourth* guess (2026-10-31): the panel is
    # the control plane, so a threshold that waits until the eleventh failure waits too late. Pinned
    # exactly, because this number is the guard's posture and a silent drift changes it.
    assert fields["login_fail_threshold"].default == 3
    # "Generous" still describes the address cap, which is meant to bound a flood and not punish an
    # office behind one network exit.
    assert fields["login_ip_limit_per_min"].default >= 30


def test_the_guard_knobs_are_runtime_editable():
    """Tightening during an incident must not need a restart."""
    from buncha_ai.settings_catalog import SETTING_LABELS
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    for key in ("login_fail_threshold", "login_fail_window_s", "login_backoff_max_s",
                "login_ip_limit_per_min", "notify_login_storm_enabled"):
        assert key in RUNTIME_SETTINGS
        assert key in SETTING_LABELS


# --------------------------------------------------------------------------- per-username backoff
def test_no_delay_until_the_threshold_is_crossed():
    with _settings(login_fail_threshold=3, login_fail_window_s=900, login_backoff_max_s=60):
        assert guard.sign_in_penalty("operator").delay_s == 0.0
        guard.record_sign_in_failure("operator")
        guard.record_sign_in_failure("operator")
        assert guard.sign_in_penalty("operator").delay_s == 0.0
        assert guard.record_sign_in_failure("operator") == 3
        assert guard.sign_in_penalty("operator").delay_s == 1.0
        guard.record_sign_in_failure("operator")
        assert guard.sign_in_penalty("operator").delay_s == 2.0


def test_the_delay_doubles_per_failure_and_is_capped():
    """The shipped curve, at the shipped numbers: 1 s at the threshold, then doubling to the cap.

    Exponential rather than one extra second per failure (#244's decision): a sustained run reaches
    the ceiling within six failures of the threshold, so the cost of guessing grows geometrically
    instead of linearly. The table is the one `docs/security.md` §4 prints, asserted in the same
    commit that can change it.
    """
    with _settings(login_fail_threshold=3, login_fail_window_s=900, login_backoff_max_s=60):
        expected = {1: 0.0, 2: 0.0, 3: 1.0, 4: 2.0, 5: 4.0, 6: 8.0, 7: 16.0, 8: 32.0,
                    9: 60.0, 10: 60.0, 11: 60.0, 12: 60.0}
        for failures in range(1, max(expected) + 1):
            guard.record_sign_in_failure("operator")
            assert guard.sign_in_penalty("operator").delay_s == expected[failures], (
                f"delay at {failures} failures"
            )


def test_a_huge_window_cannot_blow_up_the_delay_calculation():
    """The exponent is clamped before the power is taken: hundreds of failures still cost 60 s."""
    with _settings(login_fail_threshold=3, login_fail_window_s=900, login_backoff_max_s=60):
        for _ in range(400):
            guard.record_sign_in_failure("operator")
        assert guard.sign_in_penalty("operator").delay_s == 60.0


def test_the_delay_ages_out_rather_than_locking_the_account():
    """The penalty must disappear with the window: a bounded delay, never a permanent lockout."""
    with _settings(login_fail_threshold=2, login_fail_window_s=60, login_backoff_max_s=60):
        guard.record_sign_in_failure("operator")
        guard.record_sign_in_failure("operator")
        assert guard.sign_in_penalty("operator").delay_s > 0
        # Rewrite the stamps as older than the window rather than waiting 60 seconds.
        guard._failures["operator"] = [time.monotonic() - 120.0, time.monotonic() - 110.0]
        assert guard.sign_in_penalty("operator").delay_s == 0.0
        assert guard.sign_in_guard_rows() == []


def test_a_correct_sign_in_clears_the_penalty():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        guard.record_sign_in_failure("operator")
        guard.record_sign_in_failure("operator")
        assert guard.sign_in_penalty("operator").delay_s > 0
        guard.record_sign_in_success("operator")
        assert guard.sign_in_penalty("operator").delay_s == 0.0
        assert guard.sign_in_guard_rows() == []


def test_guessing_names_that_are_not_accounts_is_counted_too():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        guard.record_sign_in_failure("no-such-user")
        assert guard.record_sign_in_failure("no-such-user") == 2
        rows = guard.sign_in_guard_rows()
        assert [row.username for row in rows] == ["no-such-user"]
        assert rows[0].failures == 2


def test_snapshot_is_ordered_and_reports_the_headline_figure():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        for _ in range(3):
            guard.record_sign_in_failure("worst")
        guard.record_sign_in_failure("best")
        guard.record_sign_in_failure("best")
        assert [row.username for row in guard.sign_in_guard_rows()] == ["worst", "best"]
        assert guard.sign_in_failure_total() == 5


def test_the_admin_reset_clears_one_username_or_every_username():
    guard.record_sign_in_failure("operator")
    guard.record_sign_in_failure("intruder")
    assert guard.clear_sign_in_failures("operator") == 1
    assert guard.clear_sign_in_failures("operator") == 0  # already gone
    assert [row.username for row in guard.sign_in_guard_rows()] == ["intruder"]
    assert guard.clear_sign_in_failures() == 1
    assert guard.sign_in_guard_rows() == []


def test_case_rotation_does_not_buy_a_second_budget():
    """#677: one account is one budget, so changing the case of a guess restarts nothing.

    Before the fold, `Alice` / `alice` / `ALICE` were three counters, which made the per-username
    backoff a speed bump an attacker could step around by rotating case on every attempt. The key
    is the folded name, and that is also what the Users page row and the `login_storm` event name:
    the account being attacked, not each spelling of it.
    """
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        guard.record_sign_in_failure("MixedCase")
        assert guard.sign_in_penalty("MIXEDCASE").delay_s == 0.0
        guard.record_sign_in_failure("mixedcase")
        assert guard.sign_in_penalty("MiXeDcAsE").delay_s > 0, \
            "a second spelling of the same name started a fresh budget"
        assert guard.record_sign_in_failure("ALICE-MIXED") == 1  # a different name is untouched
        assert [row.username for row in guard.sign_in_guard_rows()][:1] == ["mixedcase"]
        guard.record_sign_in_success("MIXEDCASE")
        assert guard.sign_in_penalty("mixedcase").delay_s == 0.0
        assert guard.clear_sign_in_failures("aLiCe-mixed") == 1


def test_sign_in_answers_the_same_account_whatever_the_case_typed():
    """#677 on the route: an operator who types `CASEUSER` is the operator who typed `caseuser`.

    Uniqueness already refuses the second spelling, so exactly one row can match — folding the
    lookup is what stops the panel from answering "invalid username or password" about a real
    account because somebody typed it in a different case. A wrong password still refuses, in
    either case: folding the name is not folding the credential.
    """
    tag = uuid.uuid4().hex[:6]
    username = f"caseuser-{tag}"
    password = "casepassword1"
    _account(username, password)
    try:
        with TestClient(app) as c:
            assert _attempt(c, username.upper(), password).status_code == 303
            with TestClient(app) as other:
                refused = _attempt(other, username.upper(), "wrongpassword1")
                assert refused.status_code == 401
                assert "Invalid username or password." in refused.text
    finally:
        _drop(username)


# --------------------------------------------------------------------------- per-address bucket
def test_the_address_cap_bounds_attempts_and_reports_retry_after():
    with _settings(login_ip_limit_per_min=3):
        for _ in range(3):
            assert guard.charge_login_address("203.0.113.1") is None
        retry = guard.charge_login_address("203.0.113.1")
        assert retry is not None and retry >= 1


def test_a_successful_sign_in_refunds_its_address_token():
    """Signing in costs an address nothing, so an office behind one exit is never punished."""
    with _settings(login_ip_limit_per_min=2):
        assert guard.charge_login_address("203.0.113.9") is None
        guard.refund_login_address("203.0.113.9")
        assert guard.charge_login_address("203.0.113.9") is None
        assert guard.charge_login_address("203.0.113.9") is None
        assert guard.charge_login_address("203.0.113.9") is not None


def test_a_refund_cannot_overfill_the_bucket():
    """Correct credentials must not be usable to bank credit against a later flood."""
    with _settings(login_ip_limit_per_min=2):
        guard.charge_login_address("203.0.113.9")
        guard.refund_login_address("203.0.113.9")
        guard.refund_login_address("203.0.113.9")  # already at capacity
        assert guard.charge_login_address("203.0.113.9") is None
        assert guard.charge_login_address("203.0.113.9") is None
        assert guard.charge_login_address("203.0.113.9") is not None


def test_the_address_cap_is_per_address_and_off_at_zero():
    with _settings(login_ip_limit_per_min=1):
        assert guard.charge_login_address("203.0.113.1") is None
        assert guard.charge_login_address("203.0.113.2") is None
        assert guard.charge_login_address("203.0.113.1") is not None
    with _settings(login_ip_limit_per_min=0):
        for _ in range(500):
            assert guard.charge_login_address("203.0.113.1") is None


def test_an_unreadable_address_shares_one_bucket_instead_of_a_free_one():
    """Failing open would mean an unlimited bucket for anyone the router cannot read."""
    with _settings(login_ip_limit_per_min=2):
        assert guard.charge_login_address(None) is None
        assert guard.charge_login_address("") is None  # same sentinel bucket
        assert guard.charge_login_address(None) is not None


def test_both_stores_are_bounded_against_a_spraying_run():
    """Guessing many usernames, or arriving with many spoofed addresses, must not grow the guard."""
    original = guard._MAX_TRACKED
    guard._MAX_TRACKED = 16
    try:
        with _settings(login_fail_threshold=100, login_fail_window_s=900):
            for i in range(200):
                guard.record_sign_in_failure(f"guessed-{i}")
            assert len(guard._failures) <= 16
        with _settings(login_ip_limit_per_min=5):
            for i in range(200):
                guard.charge_login_address(f"203.0.113.{i % 251}")
            assert len(guard._address_buckets) <= 16
    finally:
        guard._MAX_TRACKED = original


# --------------------------------------------------------------------------- login_storm event
def test_a_storm_notifies_once_per_username_per_cooldown(monkeypatch):
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=3, login_fail_window_s=900, notify_login_storm_enabled=True):
        for _ in range(2):
            guard.record_sign_in_failure("operator")
        assert _drain(bus) == 0  # below the threshold: nothing to report
        guard.record_sign_in_failure("operator")
        assert _drain(bus) == 1
        assert [type(e).__name__ for e in cap.events] == ["LoginStorm"]
        for _ in range(10):
            guard.record_sign_in_failure("operator")
        assert _drain(bus) == 0  # a sustained run notifies once, not on every attempt
        assert len(cap.events) == 1


def test_the_storm_event_carries_no_password_and_no_address(monkeypatch):
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=1, login_fail_window_s=900, notify_login_storm_enabled=True):
        guard.record_sign_in_failure("operator")
    assert _drain(bus) == 1
    event = cap.events[0]
    assert event.event_name == "login_storm"
    assert event.payload() == {"username": "operator", "failures": 1, "window_s": 900}
    assert "operator" in event.headline()
    assert "password" not in str(event.payload()).lower()


def test_the_storm_event_is_gated_by_its_own_setting(monkeypatch):
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=1, login_fail_window_s=900, notify_login_storm_enabled=False):
        guard.record_sign_in_failure("operator")
    assert _drain(bus) == 0
    assert cap.events == []


def test_the_storm_event_satisfies_the_catalog_contract_and_logs_its_line():
    """Every catalog entry must render through the built-in provider without raising (#110)."""
    from buncha_ai.notify import NotifyEvent
    from buncha_ai.notify.providers import LogProvider

    event = LoginStorm(username="operator", failures=12, window_s=900)
    assert isinstance(event, NotifyEvent)  # the structural contract providers code against
    asyncio.run(LogProvider().send(event))

    with capture_logs() as logs:
        with _settings(login_fail_threshold=1, login_fail_window_s=900):
            guard.record_sign_in_failure("operator")
    storms = [entry for entry in logs if entry["event"] == "login_storm"]
    assert storms and storms[0]["username"] == "operator"


# --------------------------------------------------------------------------- POST /login wiring
def test_failed_attempts_are_recorded_and_answered_generically():
    with TestClient(app) as c:
        _csrf(c)
        assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
        assert _attempt(c, "ghost.user", "wrong-password").status_code == 401
        rows = {row.username: row.failures for row in guard.sign_in_guard_rows()}
        assert rows == {ADMIN_USER: 1, "ghost.user": 1}


def test_the_answer_says_nothing_about_which_username_exists():
    """The guard must not turn into an enumeration oracle (#244's open sub-question)."""
    with TestClient(app) as c:
        _csrf(c)
        known = _attempt(c, ADMIN_USER, "wrong-password")
        unknown = _attempt(c, "ghost.user", "wrong-password")
        assert known.status_code == unknown.status_code == 401
        assert _flash_error(known.text) == _flash_error(unknown.text) == "Invalid username or password."


# --------------------------------------------------------------------------- constant-cost (#261)
def _seed_user(username: str, *, is_active: bool) -> None:
    """A row the sign-in form can find but must refuse — the disabled-account timing arm."""
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(User(
                username=username, password_hash=hash_password("passw0rd123"), is_active=is_active
            ))
            await session.commit()

    asyncio.run(_go())


def test_every_refused_sign_in_runs_a_password_verification(monkeypatch) -> None:
    """#261: the missing verify *was* the oracle.

    The route used to short-circuit — no row, no argon2 — so an absent username was answered without
    ever paying the cost a real attempt pays. This pins the wiring rather than a stopwatch: an absent
    name must reach the verifier with no stored hash (the decoy arm), a known name with a wrong
    password must reach it with that row's hash, and a *suspended* row must reach it too instead of
    being refused on a state test alone. #292 moved that row's refusal from `is_active` to
    `deleted_at`, so the timing shape this test guards survives the change: a suspended account now
    signs in when the verify passes (pinned in `tests/test_account_disable_gate.py`), and a refused
    attempt still costs one verification whatever the reason.

    The spy is a coroutine because #398 moved the verify off the event loop; what this pins is
    unchanged — three refusals, three verifications, and only the absent-name arm carries no hash.
    """
    seen: list[str | None] = []

    async def spy(password_hash: str | None, password: str) -> bool:
        seen.append(password_hash)
        return False

    monkeypatch.setattr(web, "verify_login_password_async", spy)
    _seed_user("inactive.one", is_active=False)
    with TestClient(app) as c:
        assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
        assert _attempt(c, "ghost.user", "wrong-password").status_code == 401
        assert _attempt(c, "inactive.one", "passw0rd123").status_code == 401

    assert len(seen) == 3, f"every refusal must cost one verification: {seen}"
    assert seen[0] is not None and seen[0].startswith("$argon2"), "the real row's hash must be checked"
    assert seen[1] is None, "an absent username must take the decoy arm"
    assert seen[2] is not None and seen[2] != seen[0], "a disabled row must still verify its own hash"


def test_a_decoy_verify_costs_what_a_real_verify_costs() -> None:
    """The primitive behind the fix: `None` must not be the cheap answer.

    Asserted as a band, not an equality, because argon2's cost is the setting and the machine's speed:
    what the ticket measured was a 14–15x gap, so anything inside a factor of 2 on either side is the
    channel closed.
    """
    real = hash_password("passw0rd123")
    wrong = "definitely-not-the-password"

    def _time(hash: str | None) -> float:
        start = time.perf_counter()
        assert security.verify_login_password(hash, wrong) is False
        return time.perf_counter() - start

    real_s = min(_time(real) for _ in range(3))
    decoy_s = min(_time(None) for _ in range(3))
    assert decoy_s < real_s * 2, f"decoy {decoy_s:.3f}s vs real {real_s:.3f}s"
    assert decoy_s > real_s * 0.5, f"decoy {decoy_s:.3f}s vs real {real_s:.3f}s"


def test_an_unreadable_stored_hash_is_not_the_fast_answer() -> None:
    """A row whose hash this hasher cannot read must cost the same as one it can read."""
    def _time(hash: str) -> float:
        start = time.perf_counter()
        assert security.verify_password(hash, "wrong-password") is False
        return time.perf_counter() - start

    real = hash_password("passw0rd123")
    damaged = "$argon2id$v=19$m=not-a-number,t=3,p=1$xyz$abc"
    assert _time(damaged) > _time(real) * 0.5


def test_the_sign_in_response_time_says_nothing_about_existence() -> None:
    """The oracle the ticket measured, asserted end to end on the route.

    Before the fix: 2.4 ms for an absent username against 33.7 ms for a present one on the dev router,
    3.2 ms against 47.7 ms in-process — distributions that did not overlap, so one request per name was
    enough to classify it. Medians compared with a generous band, because this asserts the absence of
    a 14x gap and not a precise equality.

    Two things this must not accidentally measure, both of which it did before #379:

    * **The guard's own backoff.** With the shipped threshold of 3, the fourth and fifth rounds of a
      five-round run are already inside a 1 s and a 2 s `asyncio.sleep`, so part of every median was
      the penalty rather than the credential check. The threshold is pinned above the round count, and
      the test asserts afterwards that neither name owes a wait — if that pin ever slips, the medians
      are measuring the guard and this fails loudly instead of quietly. What the penalty *owes* each
      name is asserted directly, without wall-clock, by the test below.
    * **Which name happens to go first.** argon2 asks for 64 MiB per verify, so on a busy machine the
      request that opens a round absorbs whatever the machine has not warmed or scheduled yet, and the
      one right after it runs on the state the first just touched. A fixed order — present, then
      absent — therefore compared one name's cold cost against the other's warm cost and reported that
      difference as if the code produced it: `absent 61.3 ms vs present 725.0 ms` on a loaded full-suite
      run, a 12x gap that #261 had already removed from the route. Which name opens the round now
      alternates, so an effect of that kind lands on both medians. That is what "alternated so drift
      cannot favour one side" was supposed to mean.
    """
    rounds = 5

    def _timed(client: TestClient, username: str, csrf: str) -> float:
        start = time.perf_counter()
        client.post("/login", data={"username": username, "password": "wrong", "csrf_token": csrf},
                    follow_redirects=False)
        return time.perf_counter() - start

    # Above the round count: no penalty sleep can enter the measurement (see the docstring).
    with _settings(login_fail_threshold=rounds + 1, login_fail_window_s=900, login_backoff_max_s=1):
        with TestClient(app) as c:
            assert guard.sign_in_penalty(ADMIN_USER).delay_s == 0.0
            assert guard.sign_in_penalty("ghost.user").delay_s == 0.0
            samples: list[tuple[float, float]] = []
            for round_no in range(rounds):
                csrf = _csrf(c)          # the page fetch is outside both measurements
                present_first = round_no % 2 == 0
                names = (ADMIN_USER, "ghost.user") if present_first else ("ghost.user", ADMIN_USER)
                first = _timed(c, names[0], csrf)
                second = _timed(c, names[1], csrf)
                samples.append((first, second) if present_first else (second, first))
            owed = (guard.sign_in_penalty(ADMIN_USER), guard.sign_in_penalty("ghost.user"))

    present = statistics.median(p for p, _ in samples)
    absent = statistics.median(a for _, a in samples)
    assert absent > present * 0.5, f"absent {absent * 1e3:.1f} ms vs present {present * 1e3:.1f} ms"
    assert absent < present * 2, f"absent {absent * 1e3:.1f} ms vs present {present * 1e3:.1f} ms"
    # Each name failed `rounds` times and neither owes anything, so the medians above are the
    # credential check's cost and not a penalty sleep.
    assert owed[0].failures == owed[1].failures == rounds
    assert owed[0].delay_s == owed[1].delay_s == 0.0


def test_the_backoff_answers_the_same_for_a_name_with_a_row_and_one_without() -> None:
    """The guard's delay must not become the enumeration oracle #261 closed on the credential path.

    Asserted on the penalty rather than on route medians: the delay is what the route sleeps, so a
    wait that applied only to a username that exists would answer "is this a real account" by how long
    `POST /login` took. `test_a_penalised_attempt_is_answered_only_after_the_delay` proves a penalised
    attempt waits at all, and `test_guessing_names_that_are_not_accounts_is_counted_too` proves a
    guessed name is counted; nothing asserted the two wait the same amount. Measured on a live instance
    on 2026-11-07 the two names cost 1.05 s / 1.05 s and 2.05 s / 2.05 s in the rounds past the
    threshold, which is the behaviour this pins.

    The cap is kept tiny so the attempts cost milliseconds: what is being compared is that both names
    owe the same figure, not how long a real attacker waits.
    """
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=0.05):
        with TestClient(app) as c:
            for _ in range(4):
                _attempt(c, ADMIN_USER, "wrong-password")
                _attempt(c, "ghost.user", "wrong-password")
            owed = guard.sign_in_penalty(ADMIN_USER)
            guessed = guard.sign_in_penalty("ghost.user")
    assert owed.failures == guessed.failures == 4
    assert owed.delay_s == guessed.delay_s == 0.05


def test_the_login_page_never_shows_the_guard():
    """Failed-attempt visibility is admin-only: the login form must not leak it."""
    guard.record_sign_in_failure(ADMIN_USER)
    with TestClient(app) as c:
        body = c.get("/login").text
        assert "Failed sign-ins" not in body


def test_a_penalised_attempt_is_answered_only_after_the_delay():
    """The wait comes before the credential check, so the penalty costs the attacker wall-clock time."""
    with _settings(login_fail_threshold=1, login_fail_window_s=900, login_backoff_max_s=1):
        with TestClient(app) as c:
            _csrf(c)
            assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
            started = time.monotonic()
            again = _attempt(c, ADMIN_USER, "wrong-password")
            elapsed = time.monotonic() - started
            assert again.status_code == 401
            assert elapsed >= 0.9, f"expected roughly a second of delay, answered in {elapsed:.2f}s"


def test_a_flooded_address_is_answered_429_with_retry_after():
    with _settings(login_ip_limit_per_min=2):
        with TestClient(app) as c:
            _csrf(c)
            assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
            assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
            blocked = _attempt(c, ADMIN_USER, "wrong-password")
            assert blocked.status_code == 429
            assert "retry-after" in blocked.headers
            assert "Too many sign-in attempts" in blocked.text


def test_signing_in_refunds_the_address_and_clears_the_username():
    with _settings(login_ip_limit_per_min=3, login_fail_threshold=2, login_fail_window_s=900):
        with TestClient(app) as c:
            _csrf(c)
            assert _attempt(c, ADMIN_USER, "wrong-password").status_code == 401
            assert guard.sign_in_guard_rows()  # a failure is recorded
            assert _attempt(c, ADMIN_USER, ADMIN_PASS).status_code == 303
            assert guard.sign_in_guard_rows() == []  # a correct password clears the username
            # The refund is what keeps the office case true: more attempts are still accepted.
            assert guard.charge_login_address("testclient") is None
            assert guard.charge_login_address("testclient") is None


def test_padded_usernames_cannot_split_the_guard_into_separate_counters():
    with _settings(login_fail_threshold=3, login_fail_window_s=900, login_backoff_max_s=60):
        with TestClient(app) as c:
            _csrf(c)
            for attempt_name in (f"{ADMIN_USER} ", f"  {ADMIN_USER}"):
                assert _attempt(c, attempt_name, "wrong-password").status_code == 401
            rows = guard.sign_in_guard_rows()
            assert [row.username for row in rows] == [ADMIN_USER]
            assert rows[0].failures == 2


# --------------------------------------------------------------------------- Users page
def test_the_users_page_shows_failed_sign_ins_to_an_admin():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        with TestClient(app) as c:
            _login(c)
            _attempt(c, "ghost.user", "wrong-password")
            _attempt(c, "ghost.user", "wrong-password")
            page = c.get("/users").text
            assert "Failed sign-ins" in page
            assert "ghost.user" in page
            assert "clear all failed sign-ins" in page


def test_the_page_reports_the_doubled_wait_for_that_username():
    """The Users page's "next attempt waits" figure is the exponential one, not the old linear one."""
    with _settings(login_fail_threshold=3, login_fail_window_s=900, login_backoff_max_s=60):
        with TestClient(app) as c:
            _login(c)
            for _ in range(5):
                _attempt(c, "ghost.user", "wrong-password")
            rows = guard.sign_in_guard_rows()
            assert [row.delay_s for row in rows] == [4.0]
            assert "4s" in c.get("/users").text


def test_an_admin_can_clear_one_username_from_the_page():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        with TestClient(app) as c:
            _login(c)
            _attempt(c, "ghost.user", "wrong-password")
            _attempt(c, "ghost.user", "wrong-password")
            cleared = c.post(
                "/users/sign-in-failures/clear",
                data={"username": "ghost.user", "csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert cleared.status_code == 303
            assert cleared.headers["location"] == "/users"
            assert guard.sign_in_guard_rows() == []


def test_clearing_every_username_reports_how_many_were_cleared():
    with _settings(login_fail_threshold=2, login_fail_window_s=900, login_backoff_max_s=60):
        with TestClient(app) as c:
            _login(c)
            _attempt(c, "ghost.one", "wrong-password")
            _attempt(c, "ghost.two", "wrong-password")
            cleared = c.post(
                "/users/sign-in-failures/clear",
                data={"csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert cleared.status_code == 303
            assert guard.sign_in_guard_rows() == []
            # Nothing left to clear: the flash says so rather than pretending it unlocked something.
            again = c.post(
                "/users/sign-in-failures/clear",
                data={"csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert again.status_code == 303


def test_the_clear_route_is_admin_only():
    """A normal user must not be able to erase evidence of a run against their own account."""
    from buncha_ai.db import get_session_factory
    from buncha_ai.models import User
    from buncha_ai.security import hash_password

    async def _seed() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(User(
                username="plain.user", password_hash=hash_password("passw0rd123"), is_admin=False
            ))
            await session.commit()

    asyncio.run(_seed())
    with TestClient(app) as c:
        c.get("/login")
        signed_in = c.post(
            "/login",
            data={"username": "plain.user", "password": "passw0rd123", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        denied = c.post(
            "/users/sign-in-failures/clear",
            data={"username": "plain.user", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert denied.status_code == 303
        assert denied.headers["location"] == "/"


# --------------------------------------------------------------------------- what the docs promise
def test_the_documented_numbers_are_the_shipped_ones():
    """`docs/security.md` prints the threshold and the curve, `docs/deployment.md` the single-process
    caveat (#244's fourth answer). A stale number here is a stale guard posture in the guide (#109).
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    security = (root / "docs" / "security.md").read_text()
    section = security.split("### Failed sign-ins on the admin panel (#244)")[1].split("## ")[0]
    row = next(line for line in section.splitlines() if line.startswith("| `login_fail_threshold`"))
    assert row.split("|")[2].strip() == "`3`"
    assert "doubling" in section
    assert "| 9 and beyond | 60 s (`login_backoff_max_s`) |" in section
    assert "Single process is part of the guarantee" in section
    assert "login_guard" in section

    deployment = (root / "docs" / "deployment.md").read_text()
    # #970 widened this heading from the failed-sign-in guard to every `*_per_min` guard, and
    # `tests/test_docs_currency.py` now fails when a new one is not named there too.
    assert "One replica is also what makes every rate guard hold (#244)" in deployment

    # The deployment table's own row, which is the copy an operator actually reads before setting the
    # variables. It drifted once — the threshold stayed `10` and the delay stayed "growing" after the
    # shipped numbers became 3 and doubling — so the row is asserted rather than the surrounding prose.
    env_row = next(line for line in deployment.splitlines()
                   if line.startswith("| `BUNCHA_AI_LOGIN_FAIL_THRESHOLD`"))
    assert "`3` / `900` / `60` / `60`" in env_row
    assert "doubling" in env_row and "growing to the cap" not in env_row

    env = (root / ".env.example").read_text()
    assert "BUNCHA_AI_LOGIN_FAIL_THRESHOLD=3" in env
    assert "growing to the cap" not in env
    assert "doubling per extra failure" in env
