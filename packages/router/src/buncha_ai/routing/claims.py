"""The bounded-claim primitive the router's affinity records share (#476, ruling comment 15147).

Four records in this package say some version of *this machine, for a while, for this one thing*: the
`previous_response_id` chain (`routing/sticky.py`), the connection pin (`routing/pins.py`), a
conversation's residency hold (`routing/residency.py`), and — one level up, where the claimant is a
model rather than a conversation — a **model lease** (`routing/warmth.py`, `SPEC-M1`/`SPEC-M4`). They
are keyed on four different objects (a response id the client named, a credential and a model, a
conversation the router inferred, and a (machine, model) pair), they run on four different clocks, and
they fail four different ways. #476 asked whether that makes them one mechanism of three strengths; the
maintainer ruled on 2026-11-28:

    Ruled: keep the three records, and share only the primitive. Three tables, three TTLs and three
    invalidation rules stay separate; what they share is the bounded-claim primitive and one vocabulary
    — *free route → paid claim* ... No unification refactor, and no `strength` field: the guarantee that
    a displacement rule safe for a preference can never fire on a hard route is kept structurally, by
    them being different tables, rather than by a proof over one table.

The ruling named what the shared primitive is: **bounded duration, who may end it, what it costs its
holder**. This module holds those three, which is all of them, and each was written separately before it:

* **Bounded duration** — `tightest`. A claim is almost never bounded by one number. A residency wait is
  bounded by the owner's measured turn, the rest of the window, the rest of the grace, the caller's own
  ceiling and — since #632 — the borrower's allowance, and the row has to say which of those produced
  the figure (#446). #478's model lease is bounded by `min(lease_taken_at + model_lease_s, last_served +
  model_lease_idle_release_s)` and the guard's log line names which half (`"lease"` or `"idle"`). Those
  are the same question, with the same trap in it, written twice.
* **Who may end it** — `DeadlineClock`. Every claim here is held against being waited out: the window
  runs, and an observation ends it sooner — a served turn, a caller who has already paid the wait, a
  machine that went offline. The clock keeps the two events apart even though they read the same:
  a claim **expires**, which nobody chose, or is **ended**, which is a routing decision made by the
  record that owns the claim. `remaining_s` cannot tell them and a waiting caller must not try to; the
  owner can, because it is the one that called `end`.
* **What it costs its holder** — `prefix_cost_ms`. A residency hold buys a re-prefill back, a pin flip
  abandons one, a warm-wait trade weighs one against a queue drain, and a chain re-home pays one. Eight
  expressions in four modules priced that rebuild, each writing its own line over the same settings key,
  which is how four shadows and two acting paths came to quote one fleet number *by accident* rather
  than by rule. #438 measured that number 4.7× too cheap for one box; when it becomes a per-engine rate,
  this is the one place that changes.

This module is deliberately **not** a record: it holds no keys, no TTLs and no invalidation rules, and it
does not know what a pin, a chain, a pair or a waiter is. That limit is the ruling, and it is worth
saying why it is enforced by a docstring rather than by a test. The vocabulary the ruling kept — **free
route → preference → paid claim** — runs one way only: a free route cannot be moved at all, a preference
may be flipped inside a limit, and a paid claim may make another caller wait, which is its entire cost
(#570). Which rung a record sits on is decided by *which table it is in*, and no call into this module
may be read as permission to move one.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Hashable, Sequence

from ..config import Settings

# A bound is a name and a duration — in milliseconds for a residency wait, in monotonic seconds for a
# model lease, whichever unit the caller measures its claim in. The name is not decoration: it is the
# value `residency_wait_bound`, `model_lease_renewed`'s `bound_by` and every shadow's log line publish,
# and #446's whole finding was that a wait without its name cannot be read.
Bound = tuple[str, float]


def tightest(bounds: Sequence[Bound], *, otherwise: Bound) -> Bound:
    """The earliest of `bounds`, or `otherwise` when none of them is earlier.

    A claim usually has several bounds and the caller must act on the shortest, but the shortest is not
    the whole answer: a wait of exactly `conv_residency_hold_cap_s` means two different things —
    "nothing measured was shorter" and "everything measured was longer" — and only the name distinguishes
    them (#446). So the pair `(name, value)` travels together, and a caller that named the bound
    separately from the figure is a caller whose log line and ledger row can disagree.

    `otherwise` is the bound that is **always true**: the caller's own ceiling for a residency wait, the
    idle-release deadline for a model lease. That is why it wins ties and not the reverse. A named bound
    has to be *strictly* sooner to be worth naming, because two bounds that agree say nothing beyond the
    one that certainly holds, and reporting the speculative one would let a row claim a reason the router
    never measured. `#333`'s lease half has the same shape: the grace is the bound a resident always has,
    and `model_lease_s` only earns the name `"lease"` by being the earlier of the two (#478).

    Among the named `bounds` the first-listed wins a tie, so a caller that lists its bounds in the order it
    would blame them gets the order it asked for: the residency acting path lists grace before window
    exactly where both apply, and the wait is reported as the grace.
    """
    name, best = otherwise
    for candidate, value in bounds:
        if value < best:
            name, best = candidate, value
    return name, best


def prefix_cost(chars: int, ms_per_kchar: float, *, turns: float = 1.0) -> float:
    """The arithmetic every rebuild price in the router is: #165's rate over the chain, in ms.

    Split from `prefix_cost_ms` (the settings-bound form above this function's caller normally wants)
    because one reader does not have settings in hand: `routing/chain_shadow.py` is handed the rate by
    its caller so its unit test can price a chain at a number it chose, and #355's ruled wording wants
    that. Both forms exist so there is **one** arithmetic, which is the point #476 was about: before it,
    eight expressions in four modules had written this line, and each one was a chance to read a
    different rate, round differently, or forget that a missing chain is not a free rebuild.
    """
    return chars / 1000.0 * ms_per_kchar * turns


def prefix_cost_ms(chain_chars: int, settings: Settings, *, turns: float = 1.0) -> float:
    """What rebuilding `chain_chars` of prompt costs on a machine that has the model but not the cache.

    #165's calibrated prefill rate over the chain the conversation instrument measured — the figure a
    residency hold buys back, a pin flip abandons, an eviction shadow weighs a swap against, and #475's
    warm-wait trade compares against a queue drain. It answers for a chain that exists: a caller with no
    instrumented chain has **nothing to price**, and "nothing to price" is that caller's decision to make,
    not this function's, because the columns that carry it all store it as absent rather than as zero
    (#66) and only the caller knows which of its rows were ever priced.

    `turns` scales it where the ruling prices more than one turn's worth. Only `residency._saved_ms`
    uses it today (`conv_residency_credit_turns`, #439), and it is folded *before* the caller's
    truncation rather than after, so the stored integer is the same one the arithmetic always produced.

    The rate is `conv_prefill_ms_per_kchar`, one number for the whole fleet, and this is the function
    that knows it is a guess: #438 measured the same constant 4.7× too cheap on one box and roughly
    right on another, because whether a prefix survives is a property of the engine's cache policy and
    not of the router's table. Every verdict that spends this figure — #475's `wait-cheaper` count,
    #344's eviction price, the enforce ratio, #568's idle-alternative question — is therefore a
    direction and not a price until #438's per-engine rate reaches it, which is the currency #610's
    ruling (comment 22838) asks for and the reason `warm_wait.py` prints both sides instead of acting.
    """
    return prefix_cost(chain_chars, settings.conv_prefill_ms_per_kchar, turns=turns)


class DeadlineClock[Key: Hashable]:
    """A bounded set of monotonic deadlines that a claim is held against.

    Keyed on whatever its owner's identity is — `(key_id, model)` for the pin's flip window,
    `(server_id, model)` for one keyed on a machine — which is why the key is a parameter and not a type
    this module owns: it must be able to drop a whole machine by a predicate without knowing what a machine
    is, or the primitive would stop being one record's shared half and become a second record.

    This is the half of a claim that says *how long*, and nothing else: keyed by whatever the owning
    record's identity is, expiring by itself, and **endable** — which is the reason it exists rather
    than being a dict with a subtraction at each call site. A claim's deadline and the fact that ended
    it are different events read the same way:

    * it **expires**, because time passed and nobody renewed it. Nobody chose anything; the window was
      the window.
    * it is **ended**, by an observation that makes holding the claim pointless or unfair — #400's
      waiter that has already waited as long as the hold has left to run, #312's engine that answered
      again, a machine going offline. Ending is a routing decision and gets logged as one.

    Both read `remaining_s() == 0`, so a caller waiting on the deadline cannot tell them apart and must
    not try to; the record that owns the claim knows which happened because it called `end`.

    The ceiling is §5's discardability rule, not a policy: the router must not grow state with traffic.
    When it is exceeded, expired entries go first, then the **soonest-deadline** entries — the ones
    that will release themselves soonest anyway — which is what `routing/displacement.py`'s flip window
    already did before it was factored here. A clock that pruned longest-deadline-first would be
    dropping the claims callers are most likely to be waiting on.
    """

    def __init__(self, max_entries: int) -> None:
        self._max_entries = max(1, max_entries)
        self._until: dict[Key, float] = {}

    def arm(self, key: Key, seconds: float, *, now: float | None = None) -> float:
        """Hold `key` for `seconds` from `now` and return the deadline. A re-arm replaces.

        Replacing rather than extending is the default because the common renewal is a *new* hold with
        the same length, and silently stacking two holds on one key is how a busy machine's quiet period
        becomes a permanent one — the exact failure #478 was opened for, where #400's renewal pushed the
        idle-release deadline forward with every served turn and the resident never gave the machine up.
        A record that means to extend says so at its own call site.
        """
        clock = time.monotonic() if now is None else now
        until = clock + max(0.0, seconds)
        self._until[key] = until
        self._prune(clock)
        return until

    def remaining_s(self, key: Key, *, now: float | None = None) -> float:
        """Seconds this claim has left to run: 0 when it is absent, expired, or was ended.

        Reads an expired claim as absent and drops it, so the table cannot be filled by keys that were
        only ever read — the same lazy sweep `routing/pins.py`'s `get` does.
        """
        until = self._until.get(key)
        if until is None:
            return 0.0
        clock = time.monotonic() if now is None else now
        if until <= clock:
            self._until.pop(key, None)
            return 0.0
        return until - clock

    def armed(self, key: Key) -> bool:
        """Is there a deadline stored for `key`, alive or not?

        Separate from `remaining_s` because a caller that wants to know whether it is *holding*
        something — to release it, or to report that the limit has any state at all — must be able to
        ask without consuming an expired entry as a side effect.
        """
        return key in self._until

    def end(self, key: Key) -> bool:
        """End this claim early. True when there was something to end.

        Deliberately not the same as the entry expiring: the caller that ends a claim is the one that
        knows why, and it is that reason a log line carries.
        """
        return self._until.pop(key, None) is not None

    def forget_server(self, match: Callable[[Key], bool]) -> int:
        """Drop every deadline whose key `match` accepts. Returns how many.

        A predicate rather than a server id because the clocks are keyed on their owner's identity —
        `(key_id, model)` for the pin's flip window, `(server_id, model)` for one keyed on a machine —
        and this module has no idea what any of those tuples mean. Invalidating a whole machine is a
        real event for every one of them: `routing/pins.py` and `routing/warmth.py` both drop their
        memories when a server goes offline, and a clock left holding would outlive the fact.
        """
        doomed = [key for key in self._until if match(key)]
        for key in doomed:
            self._until.pop(key, None)
        return len(doomed)

    def live(self, *, now: float | None = None) -> int:
        """How many deadlines are still running. A diagnostic count, and it sweeps nothing."""
        clock = time.monotonic() if now is None else now
        return sum(1 for until in self._until.values() if until > clock)

    def clear(self) -> None:
        """Forget every deadline — test isolation, and an operator's reset of the limit."""
        self._until.clear()

    def _prune(self, now: float) -> None:
        """Keep the table bounded: expired entries first, then the soonest to expire."""
        for key in [k for k, until in self._until.items() if until <= now]:
            self._until.pop(key, None)
        if len(self._until) <= self._max_entries:
            return
        surplus = len(self._until) - self._max_entries
        for key, _until in sorted(self._until.items(), key=lambda kv: kv[1])[:surplus]:
            self._until.pop(key, None)
