"""#957: the login guard's bookkeeping is bounded on both axes — entries and key length.

`/login` is a public form, so one field arrives at 64 KiB (#448) with no length check of its own.
The guard held the folded name as the key of `_failures`, which is bounded by how many usernames it
tracks rather than by how big each one is, so a run of oversized names grew the guard's heap by the
field cap times the entry cap. `_storm_emitted` and `_signup_storm_emitted` were plain dicts: nothing
bounded them, on either axis. Both names were also written into the `login_storm` log line and onto
the notification bus, so the same run grew the log.

The fix is one cap in `_guard_key` — the single place the backoff, the Users page's guard table, the
event and the log line all get their key — plus an LRU bound on the two cooldown maps. So most of
what is pinned here is about the guard module itself, with one case through the real route to prove
the route answers a huge field the way it answers any wrong password.

Fast by design: only the route case pays for an argon2 verify, so the module stays in the quick set
rather than the long one (#354's rule).
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from buncha_ai.admin import login_guard as guard
from buncha_ai.main import app
from buncha_ai.names import MAX_NAME_LEN
from test_login_guard import _fresh_bus, _settings  # the same helpers, not a second copy of them

# Well inside the form's 64 KiB field cap, and far past the guard's cap.
BIG = "a" * (MAX_NAME_LEN * 3)
HUGE = "b" * (64 * 1024)


@pytest.fixture(autouse=True)
def _clean_guard():
    guard.reset_login_guard()
    yield
    guard.reset_login_guard()


def _tracked_cap(value: int):
    """Shrink the entry cap so a bound is reachable without 4,096 iterations of real work."""
    original = guard._MAX_TRACKED
    guard._MAX_TRACKED = value
    try:
        yield
    finally:
        guard._MAX_TRACKED = original


@pytest.fixture
def tracked_small():
    yield from _tracked_cap(16)


@pytest.fixture
def tracked_tiny():
    yield from _tracked_cap(4)


# --------------------------------------------------------------------------- the key-length axis
def test_an_oversized_username_is_shortened_before_the_guard_stores_it():
    """The finding: the name went into `_failures` whole, and that store's cap counted entries only."""
    with _settings(login_fail_threshold=100, login_fail_window_s=900):
        guard.record_sign_in_failure(HUGE)
        assert len(guard._failures) == 1
        key = next(iter(guard._failures))
        assert len(key) == MAX_NAME_LEN, "the guard held the whole 64 KiB name"

        # Every reader gets the same capped key, so the four surfaces cannot disagree about the name.
        assert guard.sign_in_penalty(HUGE).failures == 1, "the penalty read a different key"
        rows = guard.sign_in_guard_rows()
        assert len(rows) == 1 and len(rows[0].username) == MAX_NAME_LEN
        assert guard.clear_sign_in_failures(rows[0].username) == 1, \
            "the Users page's clear control cannot unlock the row it is showing"
        assert not guard._failures


def test_a_spray_of_oversized_names_cannot_grow_the_guard_by_the_field_cap(tracked_small):
    """Entries times bytes: 4,096 tracked names at 64 KiB each is 256 MB in one store."""
    with _settings(login_fail_threshold=100, login_fail_window_s=900):
        for i in range(300):
            guard.record_sign_in_failure(f"{i}-" + HUGE)
        assert len(guard._failures) <= 16
        assert sum(len(key) for key in guard._failures) <= 16 * MAX_NAME_LEN


def test_the_cap_does_not_disturb_the_fold():
    """#677's rule is untouched: the cap applies to the folded name, after stripping."""
    assert guard._guard_key("  Alice ") == guard._guard_key("alice")
    assert guard._guard_key(BIG) == "a" * MAX_NAME_LEN
    assert guard._guard_key("   " + "B" * (MAX_NAME_LEN + 9) + "  ") == "b" * MAX_NAME_LEN


def test_the_storm_line_and_event_carry_the_capped_name(monkeypatch, tracked_small):
    """The other half of the finding: every crossing wrote the whole name to the log and to the bus."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=1, login_fail_window_s=900, notify_login_storm_enabled=True):
        with capture_logs() as logs:
            guard.record_sign_in_failure(HUGE)
        assert [entry["event"] for entry in logs] == ["login_storm"]
        assert len(logs[0]["username"]) == MAX_NAME_LEN

        assert asyncio.run(bus.drain()) == 1  # the polling loop is not running in a unit test
        assert len(cap.events) == 1
        assert len(cap.events[0].username) == MAX_NAME_LEN


# --------------------------------------------------------------------------- the two cooldown maps
def test_both_storm_cooldown_maps_are_bounded(monkeypatch, tracked_small):
    """Neither map was bounded at all, so naming new usernames or arriving from new addresses grew it."""
    _bus, _ = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=1, login_fail_window_s=900, notify_login_storm_enabled=True):
        for i in range(200):
            guard.record_sign_in_failure(f"guessed-{i}")
        assert len(guard._storm_emitted) <= 16

    with _settings(signup_ip_limit_per_min=1):
        for i in range(200):
            address = f"203.0.113.{i % 100}"  # revisited, so each address is refused and storms
            guard.charge_signup_address(address)
            guard.charge_signup_address(address)
        assert len(guard._signup_storm_emitted) <= 16


def test_a_sustained_run_still_notifies_once_per_cooldown(monkeypatch, tracked_tiny):
    """The bound must not make the guard louder: one event per cooldown, not one per attempt."""
    bus, cap = _fresh_bus(monkeypatch)
    with _settings(login_fail_threshold=1, login_fail_window_s=900, notify_login_storm_enabled=True):
        guard.record_sign_in_failure("operator")
        assert asyncio.run(bus.drain()) == 1
        for _ in range(50):
            guard.record_sign_in_failure("operator")
        assert asyncio.run(bus.drain()) == 0
        assert len(cap.events) == 1
        assert list(guard._storm_emitted) == ["operator"]

        # Other names still storm, and the store stays at its cap.
        for i in range(20):
            guard.record_sign_in_failure(f"guessed-{i}")
        assert asyncio.run(bus.drain()) == 20
        assert len(cap.events) == 21
        assert len(guard._storm_emitted) <= 4


def test_an_attempt_inside_the_cooldown_touches_nothing():
    """Only an emission writes the store, so a suppressed attempt cannot evict another key's cooldown."""
    store: dict[str, float] = {}
    now = guard.time.monotonic()
    assert guard._storm_is_due(store, "operator", now) is True
    assert guard._storm_is_due(store, "operator", now + 1.0) is False
    assert list(store) == ["operator"]


# --------------------------------------------------------------------------- through the real route
def test_the_route_answers_a_huge_username_like_any_wrong_password(tracked_small):
    """No 500 and no leak, and the guard's store holds the capped key rather than the field."""
    client = TestClient(app)
    client.get("/login")
    response = client.post(
        "/login",
        data={
            "username": BIG,
            "password": "wrong-password",
            "csrf_token": client.cookies.get("lr_csrf") or "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 401, response.text
    assert "Invalid username or password." in response.text
    assert len(next(iter(guard._failures))) == MAX_NAME_LEN


def test_the_bound_is_written_down_for_someone_reading_the_guard():
    """`docs/security.md` is the operator-facing statement; the module is the code-facing one."""
    from pathlib import Path

    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert "two axes" in security and "MAX_NAME_LEN" in security and "64 KiB" in security

    source = Path(guard.__file__).read_text(encoding="utf-8")
    assert "MAX_NAME_LEN" in source and "_storm_is_due" in source
