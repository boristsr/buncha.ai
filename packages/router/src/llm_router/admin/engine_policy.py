"""#277: ``allow_private_engine_urls`` is a revocation switch, not only a save-time guard.

The switch has always been read where an engine URL is **saved** (`validate_engine_url`), and
nowhere else. So the sentence an operator reads before changing it — "setting it `false` closes
private/loopback engine URLs without a restart" (`docs/deployment.md`) — was false: turning it off
left every already-stored loopback engine dialable, `enabled`, `online` and routable, and a
completion still returned 200 (measured, ticket comment 7178). Half of this ticket is that promise
becoming true: the switch now re-reads the stored rows and takes the ones it forbids out of
rotation.

Why a marker column rather than flipping `enabled` both ways. Lifting the switch has to put back
exactly the machines **it** stopped. `enabled` alone cannot tell "this switch took it off" from
"its owner took it off", and #194 makes re-enabling a machine its owner's decision — a blanket
re-enable would spend other people's hardware on their behalf, which is precisely what #194 exists
to stop. `Server.disabled_by_guard` records the *cause*, so a release is an un-apply of the
router's own action rather than a new policy decision. It is a cause, not a second on/off switch:
routing reads `enabled` and never reads this column.

What this pass deliberately does **not** touch:

* **tunnel rows** — their `engine_url` is dialed by the agent on its own machine, not by the router
  (#283), so the switch says nothing about them;
* **rows a person had already disabled** — they are out of rotation, they get no marker, and so a
  later release leaves them exactly as that person left them;
* **rows whose owner account is parked** — #292's rule, applied to this path too: releasing a
  server is putting load on a machine whose owner is locked out of their own administration, so
  the release waits and a reactivation plus the owner's own switch brings it back;
* **URLs that fail the guard for some other reason** — a metadata address, credentials (#275), an
  address the transport cannot parse (#260), a host that does not resolve. `policy_violation`
  answers only the switch's question, so a row is never blamed on the switch for a defect the
  switch never forbade. The always-blocked tier is a different hole and stays #289's, which is
  about re-checking on the dial path.

Nothing here is a per-server audit row. #243 D records *an administrator acting on somebody
else's server*; this is a policy applying to the fleet, and the audited act is the settings write.
Each row it moves is logged as a structured line and announced on the notification bus, and the
server card says which guard left it off.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import GUARD_PRIVATE_ENGINE_URLS, ConnectMode, Server
from ..notify import EngineGuardReleased, EngineGuardStopped, emit
from ..proxy.eligibility import inactive_owner_ids
from ..proxy.ssrf import policy_violation, validate_engine_url

# The one setting this module reacts to. Named here, not read from `settings_runtime`, so this
# module stays a leaf: `settings_runtime` imports it (lazily) and must not import it back.
PRIVATE_ENGINE_URLS_KEY = "allow_private_engine_urls"


@dataclass(frozen=True)
class GuardRow:
    """One server this pass moved, or refused to move, with the sentence that says why."""

    server_id: int
    server_name: str
    detail: str


@dataclass(frozen=True)
class GuardReport:
    """What one reconcile did, in the shape the Settings page and the import result can report.

    `held` is the honest third answer: a row this guard had stopped that the release could not put
    back, because its URL now fails something the switch does not permit (a metadata address, an
    address the transport cannot parse, a host that no longer resolves) or because its owner's
    account is parked. Saying "N stayed out" is better than a report that reads as a clean undo.
    """

    switch_on: bool
    actor_name: str
    stopped: list[GuardRow] = field(default_factory=list)
    released: list[GuardRow] = field(default_factory=list)
    held: list[GuardRow] = field(default_factory=list)
    unmarked: list[GuardRow] = field(default_factory=list)

    @property
    def moved(self) -> int:
        return len(self.stopped) + len(self.released)

    def notice(self) -> str | None:
        """The sentence the Settings page appends to its own, or None when no row moved.

        It carries no "Saved." of its own: the handler already says what the write did, and two
        sentences each claiming the save would read as two messages. No apostrophes either — this
        is rendered through Jinja autoescaping as a template variable, where one would arrive at
        the browser as an entity rather than as a quote.
        """
        if self.stopped:
            shown = self.stopped[:6]
            more = f" and {len(self.stopped) - len(shown)} more" if len(self.stopped) > len(shown) else ""
            return (
                f"The private-engine URL guard took {len(self.stopped)} server(s) out of rotation: "
                f"{', '.join(row.server_name for row in shown)}{more} (#277). Their engine URLs aim "
                "at a private or loopback address, which the switch you just turned off no longer "
                "permits. Turning the switch back on puts exactly those servers back and nothing "
                "else: servers you had switched off yourself stay off."
            )
        if self.released or self.held:
            parts = []
            if self.released:
                shown = self.released[:6]
                more = f" and {len(self.released) - len(shown)} more" if len(self.released) > len(shown) else ""
                parts.append(
                    f"the guard put {len(self.released)} server(s) back into rotation: "
                    f"{', '.join(row.server_name for row in shown)}{more}"
                )
            if self.held:
                shown = self.held[:4]
                more = f" and {len(self.held) - len(shown)} more" if len(self.held) > len(shown) else ""
                parts.append(
                    f"{len(self.held)} stayed out of rotation ("
                    + "; ".join(f"{row.server_name}: {row.detail}" for row in shown) + f"){more}"
                )
            return ", but ".join(parts)
        return None


def _release_blocker(url: str) -> str | None:
    """Why the switch going back on cannot put this row back, or None when it can.

    The test is "could this URL be saved today, with the switch on" — `validate_engine_url` with
    private targets permitted. That is the same question the save path asks, so a release can never
    store a row the guard would refuse, and a metadata address or an unparseable URL is not
    silently put back into rotation. Anything it raises about is the row's own defect and is
    reported as the reason, which is also why this does not use `policy_violation`: that predicate
    deliberately ignores everything except the private tier, and the release needs the wider answer.
    """
    try:
        validate_engine_url(url or "", allow_private=True)
    except ValueError as exc:
        return str(exc)
    return None


async def reconcile_engine_urls(*, actor_name: str = "the router") -> GuardReport:
    """Apply the switch to the stored rows: stop what it now forbids, release what it freed.

    Called on every write of `allow_private_engine_urls` — the Settings page, ``PUT /settings``, a
    config import, a per-field Reset, a Reset of everything — and at startup after the persisted
    overrides are loaded, so an environment that says `false` does not leave a fleet of loopback
    engines dialable just because they were stored while it said `true`.

    One pass in both directions, chosen by the switch's current value. Every row it moves emits a
    notification and a structured log line naming the actor, because a machine going dark in a
    fleet is the fact an operator and the machine's owner both need to hear, and the settings
    response alone is only one of them.
    """
    log = get_logger("security")
    switch_on = bool(getattr(get_settings(), PRIVATE_ENGINE_URLS_KEY, True))
    report = GuardReport(switch_on=switch_on, actor_name=actor_name)

    factory = get_session_factory()
    async with factory() as db:
        rows = (
            await db.exec(
                select(Server).where(
                    Server.connect_mode == ConnectMode.direct,
                    Server.deleted_at.is_(None),
                )
            )
        ).all()
        parked = await inactive_owner_ids(db)

        for server in rows:
            marked = server.disabled_by_guard == GUARD_PRIVATE_ENGINE_URLS
            violation = policy_violation(server.engine_url or "")

            if not switch_on:
                # Only a row that is *in* rotation can be taken out of it. A row already off keeps
                # no marker: whatever turned it off is still its cause, and a release must not
                # claim it.
                if violation is not None and server.enabled:
                    server.enabled = False
                    server.disabled_by_guard = GUARD_PRIVATE_ENGINE_URLS
                    db.add(server)
                    row = GuardRow(server_id=server.id or 0, server_name=server.name, detail=violation)
                    report.stopped.append(row)
                    emit(EngineGuardStopped(server_id=server.id or 0, server_name=server.name,
                                            actor_name=actor_name, reason=violation))
                    log.warning("engine_guard_stopped", server_id=server.id, server_name=server.name,
                                actor=actor_name, reason=violation)
                elif violation is None and marked:
                    # The URL has since moved outside the private tier, so this guard is no longer
                    # what holds the row down. The row stays disabled — that switch is a person's —
                    # but the card stops crediting the guard for it.
                    server.disabled_by_guard = None
                    db.add(server)
                    report.unmarked.append(
                        GuardRow(server_id=server.id or 0, server_name=server.name,
                                 detail="its engine URL no longer aims at the private tier")
                    )
                continue

            if not marked:
                continue
            blocker = _release_blocker(server.engine_url or "")
            if blocker is not None:
                report.held.append(
                    GuardRow(server_id=server.id or 0, server_name=server.name, detail=blocker)
                )
                continue
            if server.owner_id in parked:
                # #292: putting a parked owner's machine back into rotation is not this switch's
                # call. The marker stays, so a reactivation plus the owner's own enable — which
                # clears it — is the way back.
                report.held.append(
                    GuardRow(server_id=server.id or 0, server_name=server.name,
                             detail="the account that owns it is deactivated (#292)")
                )
                continue
            server.enabled = True
            server.disabled_by_guard = None
            db.add(server)
            report.released.append(
                GuardRow(server_id=server.id or 0, server_name=server.name,
                         detail="the switch permits private engine URLs again")
            )
            emit(EngineGuardReleased(server_id=server.id or 0, server_name=server.name,
                                     actor_name=actor_name))
            log.info("engine_guard_released", server_id=server.id, server_name=server.name,
                     actor=actor_name)
        await db.commit()

    if report.stopped or report.released or report.held:
        log.info(
            "engine_guard_reconciled",
            actor=actor_name,
            allow_private_engine_urls=switch_on,
            stopped=len(report.stopped),
            released=len(report.released),
            held=len(report.held),
        )
    return report


async def enable_refusal(db: AsyncSession, server: Server) -> str | None:
    """The sentence refusing to put this row back while the switch forbids its engine URL.

    #194 already says an enable is the owner's decision; this is the other half of the same gate —
    an owner who has the switch off cannot put a private-target row back into rotation either,
    because the router would then dial an address its own policy forbids. The refusal names both
    things to change (the switch, or the URL) rather than sending the operator to look for the
    third thing, and it is read on all three enable surfaces.
    """
    if get_settings().allow_private_engine_urls:
        return None
    if server.connect_mode is not ConnectMode.direct:
        return None
    violation = policy_violation(server.engine_url or "")
    if violation is None:
        return None
    return (
        f"Cannot enable this server: its engine URL {violation}, and the switch that permits "
        "private or loopback engine URLs (allow_private_engine_urls) is off (#277). Turn that "
        "switch back on in Settings, or re-point the engine URL at an address outside the private "
        "tier."
    )


def cleared_on_enable(server: Server) -> None:
    """Drop the guard's claim on a row its owner has just switched on themselves.

    Without this, a row the guard stopped and the owner then enabled by hand would still read as
    the guard's doing — and the next release would report it as something it had put back.
    """
    server.disabled_by_guard = None
