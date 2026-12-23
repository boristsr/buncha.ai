"""#277 and #289: the engine-URL policy is enforced on the running fleet, not only where a URL is saved.

The switch has always been read where an engine URL is **saved** (`validate_engine_url`), and
nowhere else. So the sentence an operator reads before changing it — "setting it `false` closes
private/loopback engine URLs without a restart" (`docs/deployment.md`) — was false: turning it off
left every already-stored loopback engine dialable, `enabled`, `online` and routable, and a
completion still returned 200 (measured, ticket comment 7178). Half of this ticket is that promise
becoming true: the switch now re-reads the stored rows and takes the ones it forbids out of
rotation. #289 is the half a settings write cannot see, which is the *address* a stored host resolves
to: a row saved while its name answered with a permitted address stays saved, and DNS can move
underneath it, so `enforce_engine_addresses` re-asks the guard once per health cycle — both tiers —
and takes a moved row out of rotation.

Why a marker column rather than flipping `enabled` both ways. Lifting the switch has to put back
exactly the machines **it** stopped. `enabled` alone cannot tell "this switch took it off" from
"its owner took it off", and #194 makes re-enabling a machine its owner's decision — a blanket
re-enable would spend other people's hardware on their behalf, which is precisely what #194 exists
to stop. `Server.disabled_by_guard` records the *cause*, so a release is an un-apply of the
router's own action rather than a new policy decision. It is a cause, not a second on/off switch:
routing reads `enabled` and never reads this column.

The two causes are kept apart on purpose. #277's marker means "the switch took this, and the switch
puts it back"; #289's means "the address moved, and nothing puts this back by itself". A release pass
that swept moved-address rows in whenever the switch went on would put a cloud-metadata endpoint back
into rotation, so the release pass reads only `private_engine_urls` rows and a moved-address row waits
for its owner to re-enable it (#194).

What this pass deliberately does **not** touch:

* **tunnel rows** — their `engine_url` is dialed by the agent on its own machine, not by the router
  (#283), so the switch says nothing about them;
* **rows a person had already disabled** — they are out of rotation, they get no marker, and so a
  later release leaves them exactly as that person left them;
* **rows whose owner account is parked** — #292's rule, applied to this path too: releasing a
  server is putting load on a machine whose owner is locked out of their own administration, so
  the release waits and a reactivation plus the owner's own switch brings it back;
* **URLs that fail the save-time guard for some other reason** — credentials (#275), an address the
  transport cannot parse (#260), a host that does not resolve. `policy_violation` answers only the
  switch's question, so a row is never blamed on the switch for a defect the switch never forbade.
  #289's pass answers the address question instead, including the always-blocked tier the save path
  refuses and nothing else ever consulted; a lookup that fails is an availability event rather than a
  policy verdict, so a resolver outage darkens nothing.

Nothing here is a per-server audit row. #243 D records *an administrator acting on somebody
else's server*; this is a policy applying to the fleet, and the audited act is the settings write.
Each row it moves is logged as a structured line and announced on the notification bus, and the
server card says which guard left it off.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..db import get_session_factory

# #537: the disable badge's words are message ids. The bare name is what Babel's Python extractor
# matches (`i18n.gettext(…)` is a dotted call it does not see), and every call below happens at render,
# where the request's locale exists — never at import, which would freeze one language into the module.
from ..i18n import gettext
from ..logging_config import get_logger
from ..models import GUARD_ENGINE_ADDRESS, GUARD_PRIVATE_ENGINE_URLS, ConnectMode, Server
from ..notify import EngineAddressBlocked, EngineGuardReleased, EngineGuardStopped, emit
from ..proxy.eligibility import inactive_owner_ids
from ..proxy.ssrf import (
    engine_address_check,
    engine_address_verdict,
    policy_violation,
    validate_engine_url,
)
from ..routing.cut import return_to_service, take_out_of_service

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
                f"{', '.join(row.server_name for row in shown)}{more}. Their engine URLs aim "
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
                    server.guard_reason = violation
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
                    server.guard_reason = None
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
                             detail="the account that owns it is deactivated")
                )
                continue
            server.enabled = True
            server.disabled_by_guard = None
            server.guard_reason = None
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
    # #406: a guard that takes a row out of rotation is the same act as a person switching it off, so it
    # cuts the same way — the ruled list of disable sites is the switch, an admin taking a foreign server
    # out, and this quarantine. Done after the session closes: the row has landed, and a queue action for
    # a write that did not commit would be the #284 mistake in a new place.
    for row in report.stopped:
        take_out_of_service(row.server_id, reason="private-engine guard")
    for row in report.released:
        return_to_service(row.server_id)
    return report


@dataclass(frozen=True)
class AddressGuardReport:
    """What one health-cycle address pass did (#289), in the shape the cycle logs.

    `checked` counts the rows it actually resolved, which is the number that says whether the pass ran
    at all on a fleet of direct servers: a report with `checked: 0` and `stopped: 0` on a router that
    has ten direct rows is a pass that did not happen, and conflating that with a clean fleet is the
    mistake #195's report exists to make visible. Rows out of rotation, tunnel rows, and a parked
    owner's rows are not counted because they are not looked at — an address verdict about a row the
    router is not dialing is not news, and overwriting another guard's cause on a disabled row is the
    confusion the marker column exists to prevent.
    """

    switch_on: bool
    checked: int = 0
    stopped: list[GuardRow] = field(default_factory=list)

    @property
    def moved(self) -> int:
        return len(self.stopped)


async def enforce_engine_addresses() -> AddressGuardReport:
    """#289: re-ask the guard about every direct row in rotation, with **today's** DNS.

    The save-time guard was the only place the always-blocked tier was ever consulted, so a host whose
    DNS answer moved after the row was stored — a name that used to be somebody's LAN and now answers
    with the link-local metadata range — stayed `enabled`, `online` and routable, and the router kept
    sending prompts and the engine's key to a metadata endpoint. #277 closed the same hole for the
    *switch* by re-reading the rows on a settings write; a settings write cannot see a DNS change, so
    this closes it on the cycle that already runs every `health_check_interval_s`: one lookup per direct
    row, and none on the dispatch path, where the same lookup would be paid per request for a fact that
    moves at most a few times a day.

    Both tiers are answered, through the same classifier the save path uses, with the switch's current
    value as the only setting in the question: an address that has moved into the always-blocked set is
    taken out whatever the switch says, and a private one only while the switch forbids it.

    A forbidden answer takes the row out of rotation under its own marker and leaves it there. This
    pass never re-enables anything (#194), and #277's release pass cannot see these rows because that
    pass reads only `private_engine_urls` — a moved address is not something turning a switch on should
    undo. The row comes back when its owner re-enables it, and only after the address is permitted
    again, which is what :func:`enable_refusal` enforces at the door.

    A lookup that fails is not a verdict: a resolver outage would otherwise darken a healthy fleet, and
    the probe on this same cycle already reports an unreachable engine through `health_probe_failed`
    and the degraded rule. Malformed URLs produce no verdict either — credentials (#275) and a
    transport-unparseable URL (#260) are save-time refusals, not address facts.

    `getaddrinfo` is blocking and this cycle runs on the loop that serves inference, so every lookup is
    made in a worker thread.
    """
    log = get_logger("security")
    switch_on = bool(getattr(get_settings(), PRIVATE_ENGINE_URLS_KEY, True))
    stopped: list[GuardRow] = []
    checked = 0

    factory = get_session_factory()
    async with factory() as db:
        rows = (
            await db.exec(
                select(Server).where(
                    Server.connect_mode == ConnectMode.direct,
                    Server.deleted_at.is_(None),
                    Server.enabled.is_(True),
                )
            )
        ).all()
        parked = await inactive_owner_ids(db)

        for server in rows:
            if server.owner_id in parked:
                # #292: the cycle does not visit a parked owner's machine at all, and this pass does
                # not claim it either — a marker here would say the guard knows something about a row
                # whose owner cannot administer it.
                continue
            checked += 1
            resolution = await asyncio.to_thread(
                engine_address_check, server.engine_url or "", allow_private=switch_on
            )
            was_public = server.engine_address_public
            server.engine_address_public = resolution.public if resolution.verdict is None else False
            verdict = resolution.verdict
            if verdict is None:
                if server.engine_address_public != was_public:
                    db.add(server)
                continue
            db.add(server)
            server.enabled = False
            server.disabled_by_guard = GUARD_ENGINE_ADDRESS
            server.guard_reason = verdict.reason
            db.add(server)
            row = GuardRow(server_id=server.id or 0, server_name=server.name, detail=verdict.reason)
            stopped.append(row)
            emit(EngineAddressBlocked(server_id=server.id or 0, server_name=server.name,
                                      reason=verdict.reason))
            log.warning(
                "engine_address_guard_stopped",
                server_id=server.id,
                server_name=server.name,
                tier=verdict.tier,
                address=verdict.address,
                allow_private_engine_urls=switch_on,
            )
        await db.commit()

    report = AddressGuardReport(switch_on=switch_on, checked=checked, stopped=stopped)
    # #406: same as the switch pass above — a row this cycle stopped is a machine that is not to be
    # used, so its waiters and its residency end now rather than waiting out a queue the router has
    # decided cannot be served. Only stopped rows are touched: this pass never re-enables (#194).
    for row in report.stopped:
        take_out_of_service(row.server_id, reason="engine address check")
    if report.stopped:
        log.info(
            "engine_address_guard_reconciled",
            checked=report.checked,
            stopped=len(report.stopped),
            allow_private_engine_urls=switch_on,
        )
    return report


async def enable_refusal(db: AsyncSession, server: Server) -> str | None:
    """The sentence refusing to put this row back while its engine address is forbidden.

    #194 already says an enable is the owner's decision; this is the other half of the same gate — an
    owner cannot put a row the router's own policy forbids back into rotation. #277 wrote it for the
    switch, and #289 widens it to the address the host resolves to today, because an enable is the one
    way a row this guard stopped can be put back by hand and a click should not be able to aim the
    router at a metadata endpoint: the always-blocked tier is refused whatever the switch says, exactly
    as at save. The refusal names the thing to change — the URL, or the switch — rather than sending
    the operator to look for the third thing, and it is read on all three enable surfaces.

    Same lookup as the save path and the health pass, so the three cannot disagree about what an
    address is, and it runs in a worker thread for the same reason: an enable is an HTTP handler. A
    host that does not resolve gives no verdict and no refusal — being unreachable is not a reason to
    refuse somebody's machine.
    """
    if server.connect_mode is not ConnectMode.direct:
        return None
    switch_on = bool(getattr(get_settings(), PRIVATE_ENGINE_URLS_KEY, True))
    verdict = await asyncio.to_thread(
        engine_address_verdict, server.engine_url or "", allow_private=switch_on
    )
    if verdict is None:
        return None
    if verdict.tier == "blocked":
        return (
            f"Cannot enable this server: its engine URL {verdict.reason}, and that address is never a "
            "legitimate engine target. Re-point the engine URL at the engine's real address — "
            "the private-engine URL switch cannot put this row back."
        )
    return (
        f"Cannot enable this server: its engine URL {verdict.reason}, and the switch that permits "
        "private or loopback engine URLs (allow_private_engine_urls) is off. Turn that "
        "switch back on in Settings, or re-point the engine URL at an address outside the private "
        "tier."
    )


def cleared_on_enable(server: Server) -> None:
    """Drop the guard's claim on a row its owner has just switched on themselves.

    Without this, a row the guard stopped and the owner then enabled by hand would still read as
    the guard's doing — and the next release would report it as something it had put back. #289's
    marker is cleared here too, which is the only way such a row ever leaves that marker: the address
    pass has no release, so an owner's enable ends the claim and nothing else does.
    """
    server.disabled_by_guard = None
    server.guard_reason = None


# #348: the badge that says a server is out of rotation used to be written twice — once on the
# Servers card, and nowhere else, because the analytics rows carried no enable flag at all and the
# Dashboard and Analytics could not say it. Putting the shared stats table on Dashboard, Servers and
# Analytics (#204) made the omission a disagreement between pages about the same machine, which is
# the class of bug #204 was filed to stop. The words live here so the card, the stats table and the
# live poll (#120) cannot each keep their own copy of a sentence about the switch's or #277's
# behaviour. The hand-disabled sentence states #406's rule — a disable cuts, it does not drain — because
# it is the sentence an operator reads before deciding whether switching a machine off is safe.
# They are plain strings, not markup: each caller renders them inside its own `<span>`, and the
# payload hands them to `dashboard.js`, which sets them as text and an attribute rather than
# parsing HTML. #537 made them message ids, resolved at render: they are a badge's wording, and a
# locale that cannot say them shows English on the one chip that answers "is this machine out of
# rotation, and why". Each sentence interpolates its reason as `%(reason)s` rather than pasting it
# in, so a language that puts the parenthetical elsewhere can do so.


def disable_label(disabled_by_guard: str | None) -> str:
    """One word for which stop is in effect: an owner's switch, #277's switch, or #289's address.

    The three are not interchangeable, and neither are their fixes — a switch-stopped row returns by
    itself when the switch goes back on, an address-stopped row waits for its owner to re-point the
    URL and re-enable it, and a hand-stopped row waits for the hand. Naming which one left the row
    off is the whole of the difference, so it is the badge's label rather than a clause inside a
    single `disabled` one.
    """
    if disabled_by_guard == GUARD_PRIVATE_ENGINE_URLS:
        return gettext("guard off")
    if disabled_by_guard == GUARD_ENGINE_ADDRESS:
        return gettext("address off")
    return gettext("disabled")


def disable_note(disabled_by_guard: str | None, guard_reason: str | None,
                 viewer_is_owner: bool) -> str:
    """The tooltip that says what being out of rotation means here, and who can end it.

    `viewer_is_owner` selects the #194 clause on the hand-disabled case: an administrator may take a
    server off the cluster but never put one back, so a viewer who is not the owner is told whose
    switch it is. The guard branches need no such clause — neither stop is undone by a hand, which is
    why each names the thing that does put the row back. `guard_reason` is the guard's own record
    (#277's address note, #289's resolved address), read from the row rather than re-resolved: #284's
    rule is that a render pays no DNS.
    """
    if disabled_by_guard == GUARD_ENGINE_ADDRESS:
        return gettext(
            "turned off by the engine-address guard: the host in this server's engine URL now"
            " resolves somewhere the router's own policy forbids%(reason)s, so nothing new is routed"
            " here. Nothing puts this server back by itself: re-point the engine URL at the engine's"
            " real address, then enable it — while the address is still forbidden, the enable is"
            " refused."
        ) % {"reason": f" — {guard_reason}" if guard_reason else ""}
    if disabled_by_guard:
        return gettext(
            "turned off by the private-engine URL guard: this server's engine URL aims at a"
            " private or loopback address%(reason)s and the switch that permits that is off, so"
            " nothing new is routed here. Turning that switch back on puts this server back by"
            " itself; while it is off, this server cannot be enabled by hand."
        ) % {"reason": f" ({guard_reason})" if guard_reason else ""}
    # The separator is Python's, not the clause's: an id that began with a space invited a translation
    # whose first character was that space, and a model can drop it — which would print
    # `…finishes on its ownOnly its owner…` on the page. What the locale supplies is its own sentence.
    owner_note = "" if viewer_is_owner else " " + gettext(
        "Only its owner can put it back in rotation: an admin may take a server off the cluster,"
        " never enable it."
    )
    return gettext(
        "disabled by its owner: nothing new is routed here, anything still waiting for this server"
        " goes to another server that can serve it, or is refused where none can, and only the"
        " request already running finishes on its own%(owner)s"
    ) % {"owner": owner_note}
