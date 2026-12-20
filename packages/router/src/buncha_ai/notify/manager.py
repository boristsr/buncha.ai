"""Notification bus + provider registry (#110).

Emitters (status setters, the signup flow, the spike detector) call ``emit(event)``;
events land on a bounded bus, and a background bus loop (``notification_loop``,
modelled on monitor/retention_loop) delivers each event to every enabled provider.
Emitters never block and never raise: notifications must not affect the request path.

Enable/disable semantics
-----------------------
- ``notify_enabled`` — master switch. Off, events are dropped at ``emit()`` and no
  provider is ever called.
- ``notify_disabled_providers`` — per-provider disable **by name**. A provider not in
  the list is enabled by default, so a newly registered provider works with no
  setting, and turning one off never touches the others.
- Event-side gating (#111): ``notify_status_enabled`` / ``notify_signup_enabled`` /
  ``notify_spike_enabled`` switch each catalog event type; ``notify_servers`` scopes
  server-scoped events to a name allowlist (empty = all servers). Catalog entries the
  router does not gate yet pass — enabled by default, like new providers.

Storm guards
------------
- ``notify_queue_max`` bounds the bus: when saturated the *oldest* queued event is
  dropped to admit the newest (a flapping server cannot grow memory unboundedly).
- ``notify_rate_limit_per_min`` caps how many events are dispatched per minute across
  all providers (0 disables the cap), so a routing storm cannot spam every channel.
Both drop paths count (`dropped_overflow`, `dropped_rate_limited`), so silent loss is
diagnosable.

Probing: ``test_providers(event)`` answers "would this channel deliver?" for the Settings page's
*Send a test* button (#390) — each provider directly, past the queue and the storm guard, and past
``send``'s log-and-return skips, which an outside caller cannot otherwise tell from a success.

Plugging in: ``get_manager().register(provider)`` at startup (Gotify arrives via #111).
"""
from __future__ import annotations

import asyncio
import time
from collections import deque

from ..config import get_settings
from ..logging_config import get_logger
from .events import NotifyEvent
from .providers import LogProvider, NotificationProvider

_POLL_S = 1.0  # idle wake-up of the bus loop: a queued event dispatches within ~1 s

# Event-type gating (#111): catalog event name -> its enable-setting. Gated in emit(),
# like the master switch, so disabled events never queue or dispatch anywhere.
_EVENT_FLAGS: dict[str, str] = {
    "server_status_changed": "notify_status_enabled",
    "traffic_spike": "notify_spike_enabled",
    "user_registration_pending": "notify_signup_enabled",
    "login_storm": "notify_login_storm_enabled",  # #244
    "server_edited_by_admin": "notify_server_edit_enabled",  # #243 D
}


class ProbeNotApplicable:
    """What a provider's `probe()` answers when the Settings button's question does not apply to it.

    #390 gave `probe()` two answers — None ("I would try"), or a reason ("I would not reach anyone,
    and here is why"). #683 needs the third. The account-facing provider has no deployment-wide
    target: what it dials is decided per event, from rows its owners added, and an operator pressing
    *Send a test* has not configured anything for it to be wrong about. Reporting that as a
    `skipped` reason would make a perfectly wired deployment flash red forever, and the operator
    would hunt for a broken channel that does not exist — which is the same failure #390 is about,
    pointed the other way. `n/a` therefore says *nothing here is misconfigured*, and the summary does
    not count it against the channels that were dialled.
    """

    __slots__ = ("reason",)

    def __init__(self, reason: str) -> None:
        self.reason = reason


class NotificationManager:
    """The bus: a bounded deque of events + fan-out to enabled providers under the guard."""

    def __init__(self) -> None:
        self.log = get_logger("notify")
        # A plain bounded deque, deliberately NOT an asyncio.Queue: emitters and the
        # consuming loop can live on different event loops, and an asyncio.Queue binds
        # to the loop that first touches it (raising cross-loop errors once that loop
        # closes). The polling bus loop makes delivery prompt without that coupling.
        self._pending: deque[NotifyEvent] = deque(maxlen=get_settings().notify_queue_max)
        self._providers: list[NotificationProvider] = [LogProvider()]
        # Monotonic timestamps of dispatched events, for the per-minute rate guard.
        self._sent: deque[float] = deque()
        self.dropped_overflow = 0
        self.dropped_rate_limited = 0
        self.provider_errors = 0

    # ------------------------------------------------------------------ registration
    def register(self, provider: NotificationProvider) -> None:
        """Add a delivery target (idempotent by name). Built-in: LogProvider; the Gotify
        provider from #111 registers here at startup."""
        if any(p.name == provider.name for p in self._providers):
            return
        self._providers.append(provider)
        self.log.info("notify_provider_registered", provider=provider.name)

    def providers(self) -> list[NotificationProvider]:
        return list(self._providers)

    def _enabled(self, provider: NotificationProvider) -> bool:
        settings = get_settings()
        return settings.notify_enabled and provider.name not in settings.notify_disabled_providers

    def _event_allowed(self, event: NotifyEvent) -> bool:
        """Event-side gate (#111): the per-type enable flag, then the notify_servers
        allowlist scoping server-scoped events (events without a server_name — spikes,
        signups — are not server-scoped and always pass the allowlist)."""
        settings = get_settings()
        flag = _EVENT_FLAGS.get(event.event_name)
        if flag is not None and not getattr(settings, flag):
            return False
        allowed = settings.notify_servers
        if allowed:
            target = event.payload().get("server_name")
            if isinstance(target, str) and target not in allowed:
                return False
        return True

    # ------------------------------------------------------------------ emit + dispatch
    def emit(self, event: NotifyEvent) -> None:
        """Queue an event. Never blocks, never raises — emitters are hot-adjacent code.
        The master switch and the event-side gates (#111) drop here; a saturated bus
        evicts its oldest queued event."""
        if not get_settings().notify_enabled:
            return
        if not self._event_allowed(event):
            return
        maxlen = self._pending.maxlen
        if maxlen is not None and len(self._pending) >= maxlen:
            self.dropped_overflow += 1  # the append below evicts the oldest (deque maxlen semantics)
        self._pending.append(event)

    async def dispatch(self, event: NotifyEvent) -> None:
        """Deliver one event to every enabled provider, under the per-minute storm guard.
        A provider that raises is logged and skipped; the rest still receive it."""
        limit = get_settings().notify_rate_limit_per_min
        if limit:
            now = time.monotonic()
            while self._sent and now - self._sent[0] > 60.0:
                self._sent.popleft()
            if len(self._sent) >= limit:
                self.dropped_rate_limited += 1
                self.log.warning("notify_rate_limited", notify_event=event.event_name, limit=limit)
                return
        delivered = 0
        for provider in self.providers():
            if not self._enabled(provider):
                continue
            try:
                await provider.send(event)
                delivered += 1
            except Exception as exc:  # provider isolation is the contract: log and skip
                self.provider_errors += 1
                self.log.warning(
                    "notify_provider_error", provider=provider.name,
                    notify_event=event.event_name, error=str(exc),
                )
        if delivered:
            self._sent.append(time.monotonic())

    async def drain(self) -> int:
        """Dispatch everything currently queued; returns how many events were processed.
        The loop's steady-state pass, exposed for tests and one-shot flushes."""
        processed = 0
        while self._pending:
            event = self._pending.popleft()
            await self.dispatch(event)
            processed += 1
        return processed

    async def test_providers(self, event: NotifyEvent) -> list[tuple[str, str]]:
        """Probe every registered provider directly, for the Settings page's *Send a test* (#390).

        Returns ``(provider name, outcome)`` in registration order, outcome one of:

        - ``sent`` — the provider was called and did not raise;
        - ``skipped: …`` — the provider declared, from its own configuration, that it would not
          have reached anyone (Gotify's three reasons: no URL, no app token, an undecryptable one);
        - ``n/a: …`` — the question does not apply to this provider (#683): it has no
          deployment-wide channel to be wrong about, so it was not called and its answer is not
          counted against the providers that were;
        - ``disabled: …`` — never called, either because the master switch is off or because this
          provider is named in `notify_disabled_providers`;
        - ``failed: …`` — the provider raised, with its message.

        Deliberately **not** `dispatch`. Three differences, each one the point of the button:

        * It does not go through the queue, so a saturated bus cannot swallow the one answer an
          operator needs, and the answer does not arrive forty seconds after the click.
        * It bypasses the storm guard. `dispatch` counts a probe against
          `notify_rate_limit_per_min`, so an operator testing a channel during a genuine storm —
          the time they most want to know whether alerts are arriving — would get a silent nothing
          back, and a button that says nothing is worse than one that says no.
        * It asks each provider whether it *would* send before asking it to. `send` reports its
          skip reasons by logging and returning, which is right for a bus that must not raise and
          is unreadable from outside, so a probe built on `dispatch` alone would report `sent` for
          a channel with no token in it. That misreport is what this ticket exists to prevent.

        Every provider is probed, including the ones a real event would never reach: `notify_servers`
        scopes *which* machines an event is about, not which channels are wired, and a button that
        quietly skipped a provider would leave the operator testing something other than what runs.
        A provider with no deployment-wide channel at all answers `n/a` rather than a skip reason, so
        its presence on the bus cannot make a working deployment flash as broken (#683).
        """
        settings = get_settings()
        outcomes: list[tuple[str, str]] = []
        for provider in self.providers():
            if not settings.notify_enabled:
                outcomes.append((provider.name, "disabled: notifications are off"))
                continue
            if provider.name in settings.notify_disabled_providers:
                outcomes.append((provider.name, "disabled: turned off by name"))
                continue
            probe = getattr(provider, "probe", None)
            if probe is not None:
                reason = probe()
                if isinstance(reason, ProbeNotApplicable):
                    outcomes.append((provider.name, f"n/a: {reason.reason}"))
                    continue
                if reason:
                    outcomes.append((provider.name, f"skipped: {reason}"))
                    continue
            try:
                await provider.send(event)
            except Exception as exc:  # the same isolation the bus keeps, reported instead of logged
                self.provider_errors += 1
                outcomes.append((provider.name, f"failed: {exc}"))
            else:
                outcomes.append((provider.name, "sent"))
        return outcomes


_MANAGER: NotificationManager | None = None


def get_manager() -> NotificationManager:
    """The process-wide bus, created on first use (so emitters need no init ordering)."""
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = NotificationManager()
    return _MANAGER


def emit(event: NotifyEvent) -> None:
    """Module-level publish used by every router emitter; never raises into the emitter."""
    try:
        get_manager().emit(event)
    except Exception as exc:  # a broken bus must never break the emit site
        get_logger("notify").warning("notify_emit_failed", notify_event=event.event_name, error=str(exc))


async def notification_loop() -> None:
    """Background bus loop (mirrors monitor/retention_loop): drain queued events to
    providers, and run the traffic-spike check every ``notify_check_interval_s``."""
    from .detector import TrafficSpikeDetector

    manager = get_manager()
    detector = TrafficSpikeDetector(manager)
    log = get_logger("notify")
    last_tick = 0.0
    while True:
        await asyncio.sleep(min(_POLL_S, get_settings().notify_check_interval_s))
        try:
            await manager.drain()
            if time.monotonic() - last_tick >= get_settings().notify_check_interval_s:
                last_tick = time.monotonic()
                await detector.tick()
                await manager.drain()  # dispatch a spike the detector just queued, same pass
        except Exception as exc:  # a DB blip in the detector must not kill the loop
            log.warning("notify_loop_error", error=str(exc))
