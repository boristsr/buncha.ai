"""One request's patience: the single ceiling over its whole life in the router (#616 option A).

The maintainer's ruling of 2026-12-13 (comment 23139) answers a question #432 left open while raising
the tunneled head wait to 300 s. Before it, a request had **two** patience windows that knew nothing
about each other: the queue's (`queue_wait_timeout_s`, 600 s since #409) and one per engine attempt
(`tunnel_head_timeout_s`, or `upstream_read_timeout` in direct mode, 300 s each). Nothing bounded the
sum, so the arithmetic #616 measured is legal — 600 s waiting, 300 s of head wait, #104's failover
pause, another 300 s — about twenty minutes held on one caller's behalf, with the walk free to be paid
again by the next request.

One ceiling now covers the whole of it. This module is that idea in one object: taken once when the
request enters the router, carried to every place that would otherwise make a caller wait, and spent in
order. It is deliberately **not** a countdown shared by reference between the queue and the walk: the
queue's own limit still has to be able to answer first, because a caller that waited out
`queue_wait_timeout_s` is owed `504 queue_timeout` with #805's drain estimate, and a caller whose
patience ended mid-wait is owed `504 request_timeout` with nothing. Two clocks, one budget, and the
answer names whichever clock actually stopped it.

What the ceiling bounds is **waiting**, and only waiting. It may refuse to join a queue, refuse to
start another candidate, and shorten a window that has not expired yet; it never cuts an exchange an
engine has already begun answering. Truncating a stream that is being served is not budgeting a wait,
and usage accounting for a truncated answer is the half of #432 this ruling explicitly leaves out —
which is also why the clamp sits on the wait for a response **head** and nowhere after it.

None is a legitimate value at every call site: a caller with no client socket waiting on it — a
router-authored pre-warm, a config probe — is owed no ceiling, because this is a promise about how long
someone is made to wait, not a budget on internal work.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..proxy.errors import OpenAIAPIError, request_timeout_refusal


@dataclass(frozen=True)
class RequestPatience:
    """The ceiling (`ceiling_s`) and the instant it ends (`deadline`, monotonic).

    Carried as an absolute instant rather than a duration on purpose: by the time the queue asks how
    long it may hold this caller, part of the ceiling has already been spent on the way in — body
    reading, eligibility's database work, a residency hold — and a duration handed down would restart
    the allowance at every step, which is the bug the ruling exists to close.
    """

    ceiling_s: float
    deadline: float

    @classmethod
    def started_now(cls, ceiling_s: float) -> RequestPatience:
        """Take the clock at this instant. Called once per request, at the door."""
        return cls(ceiling_s=ceiling_s, deadline=time.monotonic() + ceiling_s)

    def left_s(self, now: float | None = None) -> float:
        """Seconds of patience still unspent.

        Not clamped at zero, because overdraw is a fact worth having: a caller that is 4 s past its
        ceiling and one that is exactly at it are in the same position, but a caller 200 s past it
        says the walk is spending real time after the ceiling, which is what a diagnosis wants (#66:
        an unasked question is not a zero, and a negative here is not a rounding error either).
        """
        return self.deadline - (time.monotonic() if now is None else now)

    def spent(self, now: float | None = None) -> bool:
        """Has the ceiling been reached? Checked before joining a queue and before every candidate."""
        return self.left_s(now) <= 0

    def window_s(self, wanted_s: float, now: float | None = None) -> float:
        """What a wait of `wanted_s` may actually take: never more than the patience that remains.

        Shortens only. A window already shorter than what is left comes back unchanged, so this can
        never lengthen a caller's wait, and a caller with no patience left gets a non-positive number
        rather than a silent zero-length wait it would report as a timeout of its own.
        """
        return min(wanted_s, self.left_s(now))

    def refusal(self) -> OpenAIAPIError:
        """The 504 `request_timeout` this caller is answered with, quoting its own ceiling."""
        return request_timeout_refusal(self.ceiling_s)
