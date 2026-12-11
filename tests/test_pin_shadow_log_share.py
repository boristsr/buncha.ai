"""**The pin-flip shadow logs a verdict, not every dispatch** (#672).

#352 built this shadow to answer one question: *is this client waiting behind traffic that outranks it
on the machine its pin names, while another machine it is authorized to use could start it now?* The
verdict is written on the ledger row, and a second copy goes to the container log so a live shadow
period can be read without the ledger.

The live fleet says the log copy is paying for a non-answer. On `router.example`, build
`dev-cf06e32`, read through Coolify's log API (which returns the last 500 lines), a 6-minute tail:

| lines | message |
|---|---|
| **130** | **`pin_flip_shadow`** — all 130 `verdict: no_alt` |
| 65 | `discovery_ok` |
| 44 | `tunnel_frame_unattributed` |
| 28 | `discovery_failed`, 28 `health_degraded` |

That is 26 % of everything the router writes, from one instrument, and `outranking` was **0 on 126 of
the 130** lines while `alt_startable_count` was 0 on all of them. `no_alt` is returned by
`routing/displacement.decide` on `alt_count <= 0`, *before* the outranking is read, so the dominant line
says "the pin is busy and there is nowhere else" — a fact about capacity that the row already carries,
restated four times a minute. #618 found the same shape in the residency floor's per-poll line
(71 of 500) and fixed it the same way; the shadow's share has since grown from the 47 of 500 #618
recorded.

So: a verdict that weighed something — a peer that could start the request, or waiters that outrank the
caller — is INFO. The `no_alt` case with nobody outranking is DEBUG. What must not change is the row:
`ctx.flip_verdict` is written on every path here, and `tests/test_pin_displacement.py` pins the columns,
so demoting the line cannot reduce the census Analytics reads. The two tests below assert both halves,
because a fix that trimmed the log and the record together would be worse than the noise it removed.
"""
from __future__ import annotations

import asyncio
import contextlib
import pathlib

import pytest

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.config import get_settings
from buncha_ai.models import ConnectMode, KeyPriority, ModelStatus, Server, ServerModel
from buncha_ai.proxy import router as router_module
from buncha_ai.proxy.router import Choice, _Ctx, _shadow_displacement
from buncha_ai.routing import displacement
from buncha_ai.routing.scheduler import QueueEntry, scheduler_registry

_SRC = pathlib.Path(__file__).resolve().parent.parent / "packages" / "router" / "src" / "buncha_ai"
_CHAT = "/v1/chat/completions"
_PINNED, _PEER = 11, 12
_OWNER, _STRANGER = 7, 8


class _Recorder:
    """The proxy module's logger, replaced for one test's window, writing to a list.

    Not `structlog.testing.capture_logs`, for the reason #631 filed and
    `tests/test_residency_floor_log_volume.py` documents: `configure_logging()` binds a module-level
    logger's processor chain on first use (`cache_logger_on_first_use=True`), so once any earlier test
    has booted the app a capture window sees nothing, and the filtering wrapper drops a `debug` line
    before any processor could count it. Half of what is asserted here is the level the shadow *chose*,
    which a capture window cannot observe in a full-suite run. Restoring the logger on the way out
    keeps a failing test from leaving the router logging into a closed list.
    """

    def __init__(self) -> None:
        self.entries: list[dict] = []

    def _emit(self, level: str, event: str, **fields: object) -> None:
        self.entries.append({"event": event, "log_level": level, **fields})

    def info(self, event: str, **fields: object) -> None:
        self._emit("info", event, **fields)

    def warning(self, event: str, **fields: object) -> None:
        self._emit("warning", event, **fields)

    def error(self, event: str, **fields: object) -> None:
        self._emit("error", event, **fields)

    def debug(self, event: str, **fields: object) -> None:
        self._emit("debug", event, **fields)


@contextlib.contextmanager
def _captured_shadow_logs():
    recorder = _Recorder()
    previous = router_module.log
    router_module.log = recorder
    try:
        yield recorder.entries
    finally:
        router_module.log = previous


def _shadow_lines(logs: list[dict], level: str) -> list[dict]:
    return [e for e in logs if e.get("event") == "pin_flip_shadow" and e.get("log_level") == level]


@pytest.fixture(autouse=True)
def _isolated_fleet():
    """One queue for the fleet, so one clear per test (#393's shape, `SchedulerRegistry.clear`'s words).

    `scheduler_registry.drop(id)` removes the machine and leaves its waiters parked in the shared
    `WaitQueue`, and `outranking_waiters` reads that queue filtered by what the machine may award, not by
    which machine they were parked for. Without this clear the rank-1 owner waiter the outranking test
    parks is still in the fleet queue for the next test, whose verdict then reads `displaced` — a
    cross-test leak that looks exactly like the finding under test, which is why it is documented rather
    than silently arranged. `displacement.reset()` empties the flip clock for the same reason.
    """
    scheduler_registry.clear()
    displacement.reset()
    yield
    scheduler_registry.clear()
    displacement.reset()


def _server(server_id: int, *, slots: int = 1) -> Server:
    """An unpersisted row: startability reads `id`, `max_concurrent` and the registry keyed by it."""
    return Server(
        id=server_id, owner_id=_OWNER, name=f"flip-unit-{server_id}",
        connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9", max_concurrent=slots,
    )


def _model_row(server_id: int, model: str, status: ModelStatus = ModelStatus.ready) -> ServerModel:
    return ServerModel(server_id=server_id, model_id=model, status=status)


@contextlib.contextmanager
def _settings(**overrides):
    """Override the cached settings instance for one test, restored afterwards (same helper shape as
    `tests/test_pin_displacement.py`: the shadow reads `get_settings()` on the hot path)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


@contextlib.contextmanager
def _busy_box(server: Server, *, outranking: int = 0, same_rank: int = 0):
    """A machine with no free slot, and a queue whose composition the test chooses.

    `active == max_concurrent` is what stops an enqueue from dispatching straight through, and
    `queued > 0` is what makes the pinned machine not startable (`_can_start_now`), so the shadow is
    asked a question at all. `outranking` waiters sit on a strictly better rung than the caller — the
    owner's `high` request while a `medium` stranger asks — and `same_rank` waiters sit on the caller's
    own rung, which `outranking_waiters` excludes because inside a rung the ladder orders on arrival
    (#494). A rig that could not set those apart could not prove which of the two the log line keys on.
    """
    sched = scheduler_registry.get(server)
    sched.active = server.max_concurrent

    async def _enqueue() -> None:
        loop = asyncio.get_running_loop()
        for seq, (rank, user_id) in enumerate(
                [(1, _OWNER)] * outranking + [(4, _STRANGER)] * same_rank):
            entry = QueueEntry(rank=rank, enqueue_time=1.0, seq=seq,
                               future=loop.create_future(), user_id=user_id,
                               cancelled=False, model="m")
            sched.enqueue(entry)

    asyncio.run(_enqueue())
    try:
        yield sched
    finally:
        scheduler_registry.drop(server.id)


def _ctx(*, pinned_id: int | None, sticky: bool = False) -> _Ctx:
    principal = KeyPrincipal(key_id=1, user_id=_STRANGER, priority=KeyPriority.medium,
                             privacy_mode=False, is_admin=False)
    ctx = _Ctx(principal=principal, requested="m", request_priority=KeyPriority.medium,
               virtual_profile=None, path=_CHAT)
    ctx.pinned_id = pinned_id
    ctx.sticky = sticky
    ctx.conv_chain_chars = 4_000  # 1,000 ms to rebuild at #165's rate
    return ctx


# --------------------------------------------------------------------------- the volume
def test_a_pinned_request_with_nowhere_to_go_and_nobody_outranking_it_prints_no_info_line():
    """The 126-of-130 case: one line at DEBUG, the verdict still on the row.

    The pinned machine has waiters, none of them on a rung above this caller, and no second candidate
    exists, so `decide` answers `no_alt` without ever reading the outranking. This is every pinned
    request on a fleet where one model lives on one machine — which is what the live instance showed.
    """
    with _busy_box(_server(_PINNED), outranking=0, same_rank=2), _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=_PINNED)
        _shadow_displacement(ctx, [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m"))], _CHAT, 4)

        assert ctx.flip_verdict == "no_alt", "the census keeps the verdict the row was written for"
        assert ctx.flip_cost_ms == 1_000
        assert _shadow_lines(logs, "info") == [], \
            "a verdict that weighed nothing must not be the log's largest event"
        debug = _shadow_lines(logs, "debug")
        assert len(debug) == 1
        assert debug[0]["outranking"] == 0 and debug[0]["alt_startable_count"] == 0
        assert debug[0]["server_id"] == _PINNED and debug[0]["verdict"] == "no_alt"


def test_the_same_verdict_is_still_news_when_something_outranks_the_caller():
    """The `no_alt` that #352 was built to see stays at INFO.

    Only the queue's composition differs from the test above: one waiter sits on a rung above this
    caller, so the answer is the same word about a different situation — the client *is* being displaced
    by priority, and there is nowhere to move it. That is the case the rule turns on, and it has no
    ledger column of its own, so the line is the only place it exists.
    """
    with _busy_box(_server(_PINNED), outranking=1, same_rank=0), _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=_PINNED)
        _shadow_displacement(ctx, [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m"))], _CHAT, 4)

        assert ctx.flip_verdict == "no_alt"
        assert len(_shadow_lines(logs, "info")) == 1
        assert _shadow_lines(logs, "debug") == []
        assert _shadow_lines(logs, "info")[0]["outranking"] == 1


def test_a_peer_that_could_start_the_request_is_news_whatever_the_ranking_says():
    """`alt_count > 0` is the other half of the selector: the flip the rule is about.

    The pinned box is full and an authorized peer could start this instant. Even with nobody outranking
    it the verdict is `load`, which is the case the maintainer's rule declines to endorse — so it is
    worth a line, and it is the case the Analytics card's ratios are computed from.
    """
    with _busy_box(_server(_PINNED), outranking=0, same_rank=1), \
            _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=_PINNED)
        _shadow_displacement(
            ctx,
            [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m")),
             Choice(_server(_PEER), "m", _model_row(_PEER, "m"))],
            _CHAT, 4)

        assert ctx.flip_verdict == "load"
        assert len(_shadow_lines(logs, "info")) == 1
        assert _shadow_lines(logs, "info")[0]["alt_startable_count"] == 1


def test_a_chain_turn_records_its_verdict_and_writes_no_line():
    """The sticky path never logged, and still does not: `chain` is a constraint, not a weighing.

    Asserted because the census/line split has to be a rule and not an accident of where the one call
    site happens to sit — a later refactor that "made the log complete" by logging the chain branch
    would put a third non-decision back into the same 500-line tail.
    """
    with _busy_box(_server(_PINNED), same_rank=1), _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=_PINNED, sticky=True)
        _shadow_displacement(ctx, [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m"))], _CHAT, 4)

        assert ctx.flip_verdict == "chain"
        assert ctx.flip_pinned_server_id == _PINNED
        assert _shadow_lines(logs, "info") == []
        assert _shadow_lines(logs, "debug") == []


def test_no_line_at_all_when_the_shadow_is_off_or_the_pin_is_working():
    """Off, unpinned, or a pin that could start the request: nothing is recorded and nothing prints.

    The absence of a verdict is "not evaluated" (#66), and a log line here would read as a verdict of
    "no flip needed" — the same distinction the columns keep.
    """
    settings = get_settings()
    with _settings(pin_flip_shadow_enabled=False), _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=_PINNED)
        _shadow_displacement(ctx, [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m"))],
                             _CHAT, 4)
        assert ctx.flip_verdict is None
        assert _shadow_lines(logs, "info") == [] and _shadow_lines(logs, "debug") == []
    assert settings.pin_flip_shadow_enabled is True, "the shadow is on by default, and stays so"

    with _captured_shadow_logs() as logs:
        ctx = _ctx(pinned_id=None)
        _shadow_displacement(ctx, [Choice(_server(_PINNED), "m", _model_row(_PINNED, "m"))], _CHAT, 4)
        assert ctx.flip_verdict is None
        assert _shadow_lines(logs, "debug") == []


# --------------------------------------------------------------------------- the guards
def test_the_event_has_exactly_one_producer():
    """One call site, so a second one cannot quietly restore the 26 % share.

    Same guard #618 wrote for the residency floor: the volume claim is only durable if the number of
    places that can write the line is pinned. The literal is quoted with both quotes so the setting
    names (`pin_flip_shadow_enabled`) in the catalog do not count as producers.
    """
    hits = []
    for path in _SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if '"pin_flip_shadow"' in text:
            hits.append(path.relative_to(_SRC).as_posix())
    assert hits == ["proxy/router.py"], hits


def test_the_line_is_level_selected_on_the_two_things_the_rule_turns_on():
    """The selector names both halves: an outranking waiter, or a peer that could start.

    A guard against the cheap version of this fix — `log.debug` unconditionally, which would make the
    first test pass while deleting the only place the outranking count is ever written.
    """
    text = (_SRC / "proxy" / "router.py").read_text(encoding="utf-8")
    selector = "report = log.info if outranking > 0 or alt_count > 0 else log.debug"
    assert selector in text, "the level must be chosen from the two facts, not from the verdict name"
    line = text.index(selector)
    assert text.count('report("pin_flip_shadow"', line) == 1
    assert text.count('log.info("pin_flip_shadow"') == 0
