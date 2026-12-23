"""The guard on the admin panel's unauthenticated surfaces (#244 sign-in, #290 sign-up).

The admin panel is the control plane: one guessed password buys server registration, engine
credentials and every shared model. Before #244 nothing limited failed credential attempts on the
browser surface — the router's only limiter was the per-client-key bucket on `/v1`, which is
unreachable before a key is valid. Sign-up is the panel's other door that needs no credential, and
unlike sign-in it is a *write* path: it can create account rows or approval requests (#290).

Three per-address controls, one budget for the deployment as a whole, and two per-account bounds —
on the identify door (#793) and on the password re-verification doors (#954) — all on by default (a
guard that ships `off` protects nobody):

1. **Per-username backoff** — the primary sign-in control. After `login_fail_threshold` failures
   against one username inside `login_fail_window_s`, each further attempt is answered only after a
   delay of one second, **doubling** per extra failure, capped at `login_backoff_max_s`. The
   threshold ships at 3 (#244's decision), so a dictionary run starts paying at the fourth attempt
   and reaches the ceiling by the ninth. Delays age out with the window and a correct sign-in clears
   the username, so there is **no lockout** on purpose: an attacker must not be able to lock a real
   operator out of the panel. An admin can also clear a username explicitly from the Users page.
   The budget is keyed on the **folded** name (#677), so `Alice`, `alice` and `ALICE` are one
   username here and case rotation is not a way around the delay.
2. **Per-address cap on sign-in** — a coarse token bucket (`login_ip_limit_per_min`) on top, charged
   before the credential check because that check (a database read plus an argon2 verify) is the
   work worth bounding. A successful sign-in gets its token back, so an office behind one NAT or one
   proxy exit never spends the bucket; only failures cost. On excess the login form is answered
   `429` with `Retry-After`.
3. **Per-address cap on sign-up** — the same bucket shape (`_take_address_token`) with its own
   figure, `signup_ip_limit_per_min`, because the two surfaces want different rates: 60/min suits a
   person retrying a password and is far too loose for one human applying. Charged before the form
   is validated, refunded when a submission succeeds, and answered `429` with `Retry-After`
   otherwise. Keyed by address rather than username because no identity exists yet.
4. **A sign-up budget for the deployment** (#452) — `signup_global_limit_per_min` submissions accepted
   per minute across every address together, keyed on nothing. It exists because a per-address figure
   is worth one attempt per second to anyone who can change source address, and the form answers which
   username or email already exists, so that oracle is only as bounded as the throttle in front of it.
   Past the budget every submission is refused with `Retry-After` that **doubles** per over-budget
   attempt up to `signup_backoff_max_s`. The wait is announced, never served: holding every over-budget
   submission open would trade a flood at the form for a flood of open connections at the router.

   Unlike the per-address cap, this budget refunds nothing: an accepted submission is the work, so a
   run of valid forms spends the brake as fast as a run of refused ones. The two figures differ in
   that respect on purpose — see `charge_signup_global`.
5. **Per-account cap on the identify door** (#793) — `key_identify_limit_per_min` lookups accepted
   per minute from one signed-in account, on both doors of the paste-a-key form. The door is
   authenticated, so the bucket is keyed on the account rather than the address, and it follows this
   module's sign-in pattern: charged before the lookup, refunded when the pasted value matches one of
   the caller's own keys, so only misses cost — which is also what a fishing run produces. Every miss
   answers the same "No such key." whether the value was never a key or belongs to another account,
   so the bound cannot become a way to tell the two apart. Excess is answered `429` with
   `Retry-After`. 0 turns it off.
6. **Per-account cap on confirming the password again** (#954) — `password_verify_limit_per_min`
   re-verifications accepted per minute from one signed-in account, across all three doors that ask
   for the current password: change it on the Profile page, erase the account there, and
   `POST /admin/api/v1/users/me/delete`. Those doors call `verify_password_async` directly, so before
   this ticket nothing stood in front of them — the sign-in cap and the username backoff are
   `/login`'s — and a stolen session cookie or admin token could guess the current password at Argon2
   speed: one verify is about 44 ms and at most three run at once (#398), roughly sixty a second. A
   match there is not only a sign-in — it sets a password the attacker chose, or erases the account
   permanently. Same shape as the bound above: keyed on the account, charged before the comparison
   because the comparison is the work, refunded on a match so only failures cost. Excess is answered
   `429` with `Retry-After` over REST and the same sentence as a flash on the page, and the password
   is not compared at all on a refused attempt. 0 turns it off.

Both address-keyed caps read the client address through `net.client_ip`, so both follow the same trust
rule (#443): `X-Forwarded-For` is read only when the connection came from an address the operator listed
in `trusted_proxy_cidrs`, and then from the right of the chain. An address the router cannot work out
shares one bucket rather than getting a free one. The deployment budget sits deliberately outside that
question: it is the one sign-up control whose arithmetic does not depend on whose address the header
named, which is what makes it the half that still holds when the header is a stranger's.

A username crossing the threshold emits `login_storm` on the notification bus — once per username
per cooldown, so a sustained run notifies once instead of on every attempt. The event carries the
username and the count, never the password or the address. An address refused past the sign-up cap
emits `signup_storm` on the same cooldown, carrying the address and the count and none of the
submitted fields: no username, no email, no invite code.

State is process-local, like the rate limiter (`proxy/ratelimit.py`): updates happen inside the
event loop with no intervening `await`, and every store is bounded — tracked usernames and address
buckets by an LRU cap plus idle pruning, refused sign-ups per address by `_MAX_REFUSALS_KEPT`, and
the two storm-cooldown maps by the same LRU cap as the stores beside them. A key's **length** is a
bound too (`names.MAX_NAME_LEN`, applied in `_guard_key`): a cap on entries alone would leave the
bytes per entry to whoever posts the form, because the public form's field limit is 64 KiB (#448).
That also means the guard's budget is per worker, so a deployment with N workers multiplies what an
attacker gets; `docs/deployment.md` keeps the service at one replica, and scaling out needs shared
guard state, which is not built.
"""
from __future__ import annotations

import math
import time
from collections import OrderedDict
from dataclasses import dataclass

from ..config import get_settings
from ..logging_config import get_logger
from ..names import MAX_NAME_LEN
from ..notify.events import LoginStorm, SignupGlobalStorm, SignupStorm
from ..notify.manager import emit as notify_emit
from .name_checks import fold_name


def _guard_key(username: str) -> str:
    """The identity the guard tracks a username under (#677): the folded name, capped in length.

    The backoff is per username, so before this `Alice`, `alice` and `ALICE` were three separate
    budgets spent on one guessed account — case rotation was a free way around the delay. The fold
    is `name_checks.fold_name`, the same rule the uniqueness checks use, so the guard's key and the
    account's name cannot disagree about when two spellings are one name. What the Users page and
    the `login_storm` event show is this key: the account being attacked, not each spelling.

    The cap is #957. `/login` is a public form, so one field arrives at 64 KiB (#448) with no length
    check of its own, and `_failures` is bounded by how many usernames it tracks rather than by how
    big each one is: a run of oversized names therefore grew the guard's heap by the field cap times
    `_MAX_TRACKED`, and every one of those names was also written out in the `login_storm` log line and
    onto the notification bus. The cap goes here, the one place all four readers get their key, so the
    guard, the Users page and the event cannot disagree about the spelling they are showing. A name
    this long cannot be an account in practice (`names.MAX_NAME_LEN` is the `maxlength` every other
    typed-name input declares), and two hypothetical names sharing a 120-character prefix would share
    one backoff — the cost worth paying for a bound that holds.
    """
    return fold_name(username.strip())[:MAX_NAME_LEN]


def _log():
    """The guard's logger, fetched per call rather than held at module level.

    `configure_logging()` ran with `cache_logger_on_first_use=True` until #781, and the app's lifespan
    calls it on every start; a module-level handle therefore bound to whichever processor chain
    existed at its first use and kept it after the next reconfiguration. That was harmless in
    production — one process configures logging before it serves — but it made
    `structlog.testing.capture_logs()` blind to the guard's lines once another module had started an
    app, which is how #290's tests would have made #244's log assertions fail on file order.
    #781 turned the caching off, so a module-level handle follows a reconfiguration now; the per-call
    fetch stays, because it is what makes this module's lines capturable whatever the flag says.
    """
    return get_logger("auth")

# Bound on tracked usernames / address buckets: a run across guessed names or spoofed addresses
# must not grow the guard itself. Same order of magnitude as the key cache's bound.
_MAX_TRACKED = 4096
# One login_storm event per username per this window, however long the run continues.
_STORM_COOLDOWN_S = 600.0
# The doubling delay is clamped before the power is taken. `login_backoff_max_s` caps the result far
# below 2**30 seconds, so the clamp changes nothing a real operator can reach — it only stops a
# window holding hundreds of failures from building a huge integer in order to cap it.
_MAX_BACKOFF_EXPONENT = 30
# A bucket idle past this long is full again, so keeping it proves nothing.
_BUCKET_IDLE_S = 60.0
# #290: how far back an address's *refused* sign-ups are counted for the storm event. Reuses the
# sign-in window so one figure describes "a run" on both surfaces.
_SIGNUP_STORM_WINDOW_S = 900.0
# #290: how many refusals are kept per address inside that window. Unlike a sign-in failure, which
# pays a doubling delay and therefore cannot arrive often, a refused sign-up costs the attacker
# nothing and can arrive thousands of times a minute - so an unbounded stamp list would let a flood
# grow the guard's own memory, which is the property this module's docstring promises. Past the cap
# the oldest stamps give way, and the event says "N+" rather than claiming an exact total.
_MAX_REFUSALS_KEPT = 500
# #452: the window the deployment-wide sign-up budget is measured over, and the window the over-budget
# attempts that drive its doubling are counted over. One minute, because the budget is a per-minute
# figure: the wait relaxes as the budget refills, which is the same decay the bucket itself gives a
# per-address run, so the two halves of the throttle cannot disagree about when a run is over.
_SIGNUP_GLOBAL_WINDOW_S = 60.0
# How many of those over-budget attempts are kept. Only the count matters, and the exponent is clamped
# far below this, so the bound exists to stop a flood growing a list of floats the guard will never
# need more of — the same reason `_MAX_REFUSALS_KEPT` exists.
_MAX_OVER_KEPT = 64


@dataclass(frozen=True)
class Penalty:
    """What the guard owes an attempt against one username right now."""

    failures: int  # failures still inside the configured window
    delay_s: float  # seconds to wait before answering; 0.0 means "answer now"


@dataclass(frozen=True)
class GuardRow:
    """One row of the admin panel's failed-sign-in view (#244's visibility requirement)."""

    username: str
    failures: int
    delay_s: float  # what the next attempt against this username would wait
    oldest_s: float  # age of the oldest failure still inside the window


class _IpBucket:
    """Token bucket per source address; capacity and refill are both the per-minute figure."""

    __slots__ = ("tokens", "updated")

    def __init__(self, tokens: float, updated: float) -> None:
        self.tokens = tokens
        self.updated = updated


# username -> monotonic stamps of its failures, newest last.
_failures: OrderedDict[str, list[float]] = OrderedDict()
# address -> attempt bucket, and the key it was charged under (so a refund finds the same bucket).
_address_buckets: OrderedDict[str, _IpBucket] = OrderedDict()
# #793: account -> identify bucket. The identify door is authenticated, so its bound is keyed on the
# account rather than the address; same bucket shape, same charge-first/refund-on-match semantics.
_identify_buckets: OrderedDict[str, _IpBucket] = OrderedDict()
# #954: account -> password re-verification bucket. Three doors ask an already-signed-in account for
# its current password again, and none of them was bounded: the sign-in cap and the username backoff
# are `/login`'s. Keyed on the account, not the address, for the same reason as the bucket above —
# the caller has already identified itself, and an address-keyed figure would let one stolen session
# guess faster by changing where it arrives from.
_verify_buckets: OrderedDict[str, _IpBucket] = OrderedDict()
# username -> when its last login_storm was emitted (cooldown). A cooldown store is bookkeeping an
# attacker can name, so it is LRU-bounded like the stores above it (#957): an evicted entry only means
# that username's next threshold crossing notifies again, which is a duplicate event, not an open door.
_storm_emitted: OrderedDict[str, float] = OrderedDict()
# #290: address -> sign-up buckets, and the refusals that address has caused. Sign-up is bounded on
# the address rather than a username, because the form creates rows before any identity exists.
_signup_buckets: OrderedDict[str, _IpBucket] = OrderedDict()
_signup_refusals: OrderedDict[str, list[float]] = OrderedDict()
_signup_storm_emitted: OrderedDict[str, float] = OrderedDict()
# #452: the deployment-wide sign-up budget — one bucket for the whole router, and the monotonic stamps
# of the attempts that found it empty. Keyed on nothing at all: that is the point. An address-keyed
# figure is worth one attempt per second to anyone who can change source address, and this half of the
# throttle exists precisely so that changing source address buys nothing.
_signup_global_bucket: _IpBucket | None = None
_signup_over_budget: list[float] = []
_signup_global_storm_emitted: float | None = None


def reset_login_guard() -> None:
    """Drop all guard state, sign-in and sign-up both (used by tests)."""
    global _signup_global_bucket, _signup_global_storm_emitted
    _failures.clear()
    _address_buckets.clear()
    _storm_emitted.clear()
    _signup_buckets.clear()
    _signup_refusals.clear()
    _signup_storm_emitted.clear()
    _signup_global_bucket = None
    _signup_over_budget.clear()
    _signup_global_storm_emitted = None
    _identify_buckets.clear()
    _verify_buckets.clear()


def _limits() -> tuple[int, int, float, int]:
    """(threshold, window s, max delay s, per-address cap), read per call — so an edit on the
    Settings page takes effect on the next attempt without a restart (#244's decision)."""
    settings = get_settings()
    return (
        settings.login_fail_threshold,
        settings.login_fail_window_s,
        settings.login_backoff_max_s,
        settings.login_ip_limit_per_min,
    )


def _address_key(ip: str | None) -> str:
    """Bucket key for a client address.

    `net.client_ip` can return None when the transport gives no peer address. Bucketing those
    attempts together keeps the cap honest: failing open would mean an attacker gets an unlimited
    bucket by presenting an address the router cannot read.
    """
    return ip or "unknown"


def _failures_in_window(username: str, now: float, window_s: int) -> list[float]:
    """Failures still inside the window, pruning older ones as the guard reads them."""
    stamps = [t for t in _failures.get(username, []) if now - t <= window_s]
    if stamps:
        _failures[username] = stamps
        _failures.move_to_end(username)
    else:
        _failures.pop(username, None)
    return stamps


def _consume(bucket: _IpBucket, now: float, limit: int) -> int | None:
    """Refill, then take one token; return the seconds to wait when the bucket is empty."""
    refill = limit / 60.0
    bucket.tokens = min(float(limit), bucket.tokens + (now - bucket.updated) * refill)
    bucket.updated = now
    if bucket.tokens < 1.0:
        return max(1, math.ceil((1.0 - bucket.tokens) / refill))
    bucket.tokens -= 1.0
    return None


def _take_address_token(
    store: OrderedDict[str, _IpBucket], ip: str | None, limit: int, now: float
) -> int | None:
    """One attempt token from this address's bucket; `Retry-After` seconds when it is empty.

    Shared by both bounded surfaces (#244's sign-in and #290's sign-up) so the bucket semantics —
    capacity and refill both the per-minute figure, idle buckets dropped, the store LRU-bounded —
    cannot drift apart between them.
    """
    key = _address_key(ip)
    stale = [a for a, b in store.items() if now - b.updated > _BUCKET_IDLE_S]
    for addr in stale:
        store.pop(addr, None)

    bucket = store.get(key)
    if bucket is None:
        if len(store) >= _MAX_TRACKED:
            store.popitem(last=False)  # least recently used
        bucket = _IpBucket(float(limit), now)
        store[key] = bucket
    else:
        store.move_to_end(key)

    return _consume(bucket, now, limit)


def _refund_address_token(store: OrderedDict[str, _IpBucket], ip: str | None, limit: int) -> None:
    """Give an address its token back, capped at capacity so success cannot bank credit."""
    bucket = store.get(_address_key(ip))
    if bucket is not None:
        bucket.tokens = min(float(limit), bucket.tokens + 1.0)


def charge_login_address(ip: str | None) -> int | None:
    """Consume one attempt token for the address; return `Retry-After` seconds when out of tokens.

    `login_ip_limit_per_min = 0` disables the cap. The charge lands before the credential check
    because that check is the work being bounded; `refund_login_address` gives it back on a success.
    """
    _, _, _, limit = _limits()
    if limit <= 0:
        return None

    retry_after = _take_address_token(_address_buckets, ip, limit, time.monotonic())
    if retry_after is not None:
        _log().warning("login_ip_capped", ip=_address_key(ip), limit=limit, retry_after=retry_after)
    return retry_after


def refund_login_address(ip: str | None) -> None:
    """Return the token an attempt paid when the credential turned out correct.

    This is what keeps the address cap from punishing a legitimate office: signing in costs
    nothing, only failing does. A refund never exceeds capacity, so correct credentials cannot be
    used to bank credit against a later flood.
    """
    _, _, _, limit = _limits()
    if limit <= 0:
        return
    _refund_address_token(_address_buckets, ip, limit)


def charge_key_identify(user_id: int) -> int | None:
    """Consume one identify token for the account; return `Retry-After` seconds when out of tokens.

    The bound on #793's paste-a-key door, and it follows the sign-in pattern above: the charge lands
    before the lookup because the hash and the indexed read are the work being bounded, and
    `refund_key_identify` gives it back when the value matches, so an operator working through their
    own keys is never throttled and only misses cost — which is also what a fishing run produces,
    and the cap is for that. `key_identify_limit_per_min = 0` disables the cap. Keyed on the account
    rather than the address because the door is authenticated; the cap logs the account and the wait,
    never the pasted value (#793's ruling: the value reaches no log line).
    """
    limit = get_settings().key_identify_limit_per_min
    if limit <= 0:
        return None
    retry_after = _take_address_token(_identify_buckets, f"user:{user_id}", limit, time.monotonic())
    if retry_after is not None:
        _log().warning("key_identify_capped", user_id=user_id, limit=limit, retry_after=retry_after)
    return retry_after


def refund_key_identify(user_id: int) -> None:
    """Return the token a lookup paid when the pasted value matched the account's own key."""
    limit = get_settings().key_identify_limit_per_min
    if limit <= 0:
        return
    _refund_address_token(_identify_buckets, f"user:{user_id}", limit)


def password_verify_refusal(retry_after: int) -> str:
    """The one sentence both doors answer when the account's re-verification budget is empty (#954).

    Shared rather than written twice because the page and the REST route describe one flag, and #60's
    rule is that they say it in the same words. It names the wait, not the password: the attempt that
    reads this has not been compared, so nothing here can hint at whether the guess was close.
    """
    return f"Too many attempts to confirm your password. Try again in {retry_after} seconds."


def charge_password_verify(user_id: int) -> int | None:
    """Consume one password re-verification token for the account; `Retry-After` seconds when out.

    #954's bound on the three doors that ask a signed-in account for its current password again, and
    it follows this module's pattern rather than inventing a second one: the charge lands **before**
    `verify_password_async`, because that Argon2 comparison is the work an attacker is spending the
    router's CPU on, and `refund_password_verify` gives it back when the password matches, so an
    operator who mistypes once and then gets it right is not punished while a guessing run is — a run
    of misses is exactly what that attack produces. Keyed on the account, like #793's identify bucket:
    the door is authenticated, and a per-address figure would let one stolen session guess faster by
    arriving from elsewhere. `password_verify_limit_per_min = 0` disables the cap.
    """
    limit = get_settings().password_verify_limit_per_min
    if limit <= 0:
        return None
    retry_after = _take_address_token(_verify_buckets, f"user:{user_id}", limit, time.monotonic())
    if retry_after is not None:
        _log().warning("password_verify_capped", user_id=user_id, limit=limit,
                       retry_after=retry_after)
    return retry_after


def refund_password_verify(user_id: int) -> None:
    """Return the token a re-verification paid when the password matched (#954)."""
    limit = get_settings().password_verify_limit_per_min
    if limit <= 0:
        return
    _refund_address_token(_verify_buckets, f"user:{user_id}", limit)


def charge_signup_address(ip: str | None) -> int | None:
    """Consume one sign-up token for the address (#290); `Retry-After` seconds when out of tokens.

    `signup_ip_limit_per_min = 0` disables the cap. The charge is the first thing the route does,
    because what it bounds is the work a submission triggers — an MX lookup, a uniqueness query and
    an argon2 hash — and the rows it can create. Refused addresses are counted per window and the
    count crosses into a `signup_storm` event once per cooldown, carrying the address and the number
    and none of the submitted fields.
    """
    limit = get_settings().signup_ip_limit_per_min
    if limit <= 0:
        return None

    now = time.monotonic()
    key = _address_key(ip)
    retry_after = _take_address_token(_signup_buckets, ip, limit, now)
    if retry_after is None:
        return None

    _log().warning("signup_ip_capped", ip=key, limit=limit, retry_after=retry_after)
    refusals, saturated = _record_signup_refusal(key, now)
    if _storm_is_due(_signup_storm_emitted, key, now):
        notify_emit(SignupStorm(
            address=key, refusals=refusals, window_s=int(_SIGNUP_STORM_WINDOW_S), saturated=saturated
        ))
        _log().warning("signup_storm", address=key, refusals=refusals, saturated=saturated)
    return retry_after


def _storm_is_due(store: OrderedDict[str, float], key: str, now: float) -> bool:
    """Whether to emit a storm event for ``key`` now, remembering that it was emitted.

    One helper for both storm events (#957) so the two cooldowns cannot drift, and so the store is
    bounded like the ones beside it. The order matters: an existing key refreshes its position rather
    than counting as new, so a long run against one username cannot push other usernames' cooldowns
    out of the store.
    """
    last = store.get(key)
    if last is not None and now - last < _STORM_COOLDOWN_S:
        return False
    if key not in store and len(store) >= _MAX_TRACKED:
        store.popitem(last=False)
    store[key] = now
    return True


def _record_signup_refusal(key: str, now: float) -> tuple[int, bool]:
    """Count one refused sign-up for the storm event; returns (count in window, saturated).

    Bounded on purpose (see `_MAX_REFUSALS_KEPT`): refused sign-ups pay no delay the way failed
    sign-ins do, so a flood can outpace the counter. The oldest stamps give way first, keeping the
    most recent run — the one an operator would act on.
    """
    stamps = [t for t in _signup_refusals.get(key, []) if now - t <= _SIGNUP_STORM_WINDOW_S]
    if key not in _signup_refusals and len(_signup_refusals) >= _MAX_TRACKED:
        _signup_refusals.popitem(last=False)
    stamps.append(now)
    saturated = len(stamps) > _MAX_REFUSALS_KEPT
    if saturated:
        del stamps[: len(stamps) - _MAX_REFUSALS_KEPT]
    _signup_refusals[key] = stamps
    return len(stamps), saturated


def refund_signup_address(ip: str | None) -> None:
    """Give the address its token back when the sign-up actually succeeded (#290).

    Same reasoning as the login refund, and more necessary here: a shared office exit can hold
    several genuine applicants at once, and a cap this tight would otherwise punish them. Only
    refusals cost.
    """
    limit = get_settings().signup_ip_limit_per_min
    if limit <= 0:
        return
    _refund_address_token(_signup_buckets, ip, limit)


def signup_refusal_rows() -> list[tuple[str, int]]:
    """Refused sign-ups per address, newest-run first — for tests and the log line, not a page.

    Deliberately not on the Users page: sign-up refusals are per address, and an admin panel that
    lists which addresses were refused is a map of who is being turned away. The event and the log
    line are the surface. The count saturates at `_MAX_REFUSALS_KEPT` - the same bound the event
    reports as "N+" - because a flood must not be able to grow the guard's own memory.
    """
    now = time.monotonic()
    rows = [
        (key, len([t for t in stamps if now - t <= _SIGNUP_STORM_WINDOW_S]))
        for key, stamps in _signup_refusals.items()
        if any(now - t <= _SIGNUP_STORM_WINDOW_S for t in stamps)
    ]
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def _signup_global_limits() -> tuple[int, int]:
    """(per-minute budget, backoff cap), read per call like #244's figures.

    Both halves of the sign-up throttle are therefore tunable during an incident from the Settings
    page: the per-address figure (#290) and the deployment-wide one below (#452).
    """
    settings = get_settings()
    return settings.signup_global_limit_per_min, settings.signup_backoff_max_s


def _record_signup_over_budget(now: float) -> tuple[int, bool]:
    """Count one attempt that found the deployment budget empty: (count in window, saturated).

    Stamps arrive in monotonic order, so the window slides by dropping from the front, and the length
    is clipped at `_MAX_OVER_KEPT` for the same reason the per-address refusal list is: the wait the
    guard announces is what matters, not an exact tally of a flood that has not stopped yet.
    """
    cutoff = now - _SIGNUP_GLOBAL_WINDOW_S
    while _signup_over_budget and _signup_over_budget[0] <= cutoff:
        _signup_over_budget.pop(0)
    _signup_over_budget.append(now)
    saturated = len(_signup_over_budget) > _MAX_OVER_KEPT
    if saturated:
        del _signup_over_budget[:-_MAX_OVER_KEPT]
    return len(_signup_over_budget), saturated


def _signup_backoff_s(over_budget: int, cap: int) -> int:
    """The seconds an over-budget attempt is told to wait: 1 s, then doubling, capped (`0` = no growth).

    The shape is #244's, moved from a username to the deployment: the first attempt past the budget
    waits a second and each further one doubles, so a sustained harvest reaches the ceiling within six
    attempts of starting and then costs the ceiling every time. `signup_backoff_max_s = 0` leaves the
    growth out and returns 0, which means the refusal carries the bucket's own refill estimate — the
    shape #290 shipped — rather than no refusal at all. The refusal itself is the brake; this is the
    part that tells a well-behaved client to stop asking.
    """
    if cap <= 0:
        return 0
    exponent: int = min(max(over_budget - 1, 0), _MAX_BACKOFF_EXPONENT)
    delay: int = 2 ** exponent
    return min(cap, delay)


def charge_signup_global(ip: str | None) -> int | None:
    """Consume one token from the deployment-wide sign-up budget (#452); `Retry-After` when empty.

    The second half of the sign-up throttle, and the half the per-address figure cannot be: a cap on
    submissions **across the router**, so changing source address buys nothing and `X-Forwarded-For`
    being believed or not (#443) changes nothing about it. #452's ruling is that the form keeps
    answering which username or email already exists, and that this budget — not a vaguer answer — is
    what bounds how often that can be asked. The first `signup_global_limit_per_min` submissions of a
    minute are admitted whatever address they come from; past that every one is refused with a wait
    that doubles per over-budget attempt up to `signup_backoff_max_s`.

    `ip` is not a key here. It is carried on the log line and the event only, as the attempt that
    happened to notice the budget was gone.

    The wait is announced rather than served: unlike a failed sign-in, which holds one attempt against
    one username, holding every over-budget sign-up open would turn a flood at the form into a flood of
    open connections against the router, which is the worse trade. #290's per-address cap answers 429
    for the same reason.

    **Every submission costs this one, accepted ones included** — deliberately unlike #290's
    per-address rule, which refunds a success. The asymmetry is the point of having two figures: the
    address refund exists so a genuine office is not squeezed for its own applicants' successes, while
    this budget bounds the work the router does for the form, and an *accepted* submission is the most
    expensive kind (an argon2 hash, a row, a notification). Refunding successes here would mean a run
    that submits nothing but valid forms — the shape that floods the Users page with approval requests
    — never spends the brake at all, which is precisely the run #452's ruling says must not be able to
    rotate its way past it.
    """
    limit, cap = _signup_global_limits()
    if limit <= 0:
        return None

    global _signup_global_bucket, _signup_global_storm_emitted
    now = time.monotonic()
    if _signup_global_bucket is None:
        _signup_global_bucket = _IpBucket(float(limit), now)
    retry_after = _consume(_signup_global_bucket, now, limit)
    if retry_after is None:
        return None

    over_budget, saturated = _record_signup_over_budget(now)
    retry_after = max(retry_after, _signup_backoff_s(over_budget, cap))
    _log().warning(
        "signup_global_capped",
        limit=limit,
        over_budget=over_budget,
        retry_after=retry_after,
        tripped_by=_address_key(ip),
    )
    last = _signup_global_storm_emitted
    if last is None or now - last >= _STORM_COOLDOWN_S:
        _signup_global_storm_emitted = now
        notify_emit(SignupGlobalStorm(
            over_budget=over_budget,
            limit_per_min=limit,
            window_s=int(_SIGNUP_GLOBAL_WINDOW_S),
            saturated=saturated,
        ))
        _log().warning("signup_global_storm", over_budget=over_budget, limit=limit,
                       saturated=saturated)
    return retry_after


def sign_in_penalty(username: str) -> Penalty:
    """The delay the next attempt against this username owes. `login_backoff_max_s = 0` disables it.

    One second for the failure that crosses the threshold, then **doubling** per extra failure
    (3 → 1 s, 4 → 2 s, 5 → 4 s … 9 and beyond → the cap), so a sustained run reaches the ceiling
    within six failures of the threshold instead of seven. Exponential is the point: the cost of a
    guessing run grows geometrically while the penalty stays a wait rather than a lockout — it ages
    out with the window, a correct sign-in clears the username, and an admin can clear it by hand.
    The exponent is clamped before the power is taken, so a window holding hundreds of failures
    cannot build a huge integer just to cap it.
    """
    threshold, window_s, max_s, _ = _limits()
    stamps = _failures_in_window(_guard_key(username), time.monotonic(), window_s)
    if max_s <= 0 or len(stamps) < threshold:
        return Penalty(failures=len(stamps), delay_s=0.0)
    exponent = min(len(stamps) - threshold, _MAX_BACKOFF_EXPONENT)
    return Penalty(failures=len(stamps), delay_s=min(float(max_s), float(2 ** exponent)))


def record_sign_in_failure(username: str) -> int:
    """Record a failed attempt and return the failures now in the window for that username.

    Crossing the threshold emits `login_storm` once per cooldown window and logs one warning line.
    The username is recorded whether or not it exists: guessing names that are not accounts is the
    same attack and gets the same penalty.
    """
    threshold, window_s, _, _ = _limits()
    now = time.monotonic()
    username = _guard_key(username)
    stamps = _failures_in_window(username, now, window_s)
    stamps.append(now)
    if username not in _failures and len(_failures) >= _MAX_TRACKED:
        _failures.popitem(last=False)
    _failures[username] = stamps
    _failures.move_to_end(username)

    # `and`, not nesting, because `_storm_is_due` records the emission: the short-circuit order is
    # the same one the two checks had before, and a username below the threshold never touches it.
    if (threshold > 0 and len(stamps) >= threshold
            and _storm_is_due(_storm_emitted, username, now)):
        notify_emit(LoginStorm(username=username, failures=len(stamps), window_s=window_s))
        _log().warning("login_storm", username=username, failures=len(stamps), window_s=window_s)
    return len(stamps)


def record_sign_in_success(username: str) -> None:
    """A correct password clears that username's penalty.

    The penalty exists to slow a guessing run, not to punish an operator who mistyped twice and
    then signed in correctly.
    """
    username = _guard_key(username)
    _failures.pop(username, None)
    _storm_emitted.pop(username, None)


def clear_sign_in_failures(username: str | None = None) -> int:
    """Admin unlock (#244's explicit reset): clear one username, or every username if none named.

    Returns how many usernames were cleared. Address buckets are left alone — they refill by
    themselves, and clearing them is not what unlocking an account means.
    """
    if username is None:
        count = len(_failures)
        _failures.clear()
        _storm_emitted.clear()
        return count
    username = _guard_key(username)
    cleared = _failures.pop(username, None) is not None
    _storm_emitted.pop(username, None)
    return 1 if cleared else 0


def sign_in_guard_rows() -> list[GuardRow]:
    """Usernames currently carrying failures, worst first — what the Users page shows."""
    _, window_s, max_s, _ = _limits()
    now = time.monotonic()
    rows: list[GuardRow] = []
    for username in list(_failures):
        stamps = _failures_in_window(username, now, window_s)
        if not stamps:
            continue
        delay_s = sign_in_penalty(username).delay_s if max_s > 0 else 0.0
        rows.append(GuardRow(
            username=username,
            failures=len(stamps),
            delay_s=delay_s,
            oldest_s=now - stamps[0],
        ))
    rows.sort(key=lambda row: (-row.failures, row.username))
    return rows


def sign_in_failure_total() -> int:
    """Failed attempts still inside the window across all usernames — the panel's headline figure."""
    _, window_s, _, _ = _limits()
    now = time.monotonic()
    return sum(len(_failures_in_window(username, now, window_s)) for username in list(_failures))
