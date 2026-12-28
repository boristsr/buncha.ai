"""Why nothing could serve a request, written on the refusal row (#341).

An out-of-queue refusal (#133) used to carry one fact — `error_class` — and nothing else, because
every reason the router had was computed upstream and thrown away: eligibility drops a server whose
wire does not speak the request's protocol (#192), a server with no row for that model id, a server
whose availability mode blocks it (#99), a server that answers `false` to a capability (#64) and a
host a trusted verdict rules out for the route (#327/#330), and none of that survives into the row.
So the storm #338 measured wrote 146,787 null-server rows that could say *"someone hammered this
model"* and not *"and here is why nothing could answer it"*: the Requests page had nothing to show
and Analytics' `server_id IS NULL` views could only count.

This is that missing fact, as a bounded string assembled where the refusal is raised. Three rules
shape it:

* **it is a note, not a verdict.** It records exclusions that actually happened while admitting this
  request — never a guess about what would have happened, which is the same line `_log_row` draws at
  `model_status` (#227) and `prompt_tokens` draws at #66. Nothing is written when nothing was
  excluded: the column stays NULL rather than becoming an empty string or a `0`.
* **it names servers by id, never by what a caller may not see.** The pairs are `server_id:reason`.
  Names stay in the operator's log line, as `queue_full_all_candidates` and `model_load_failed_all_candidates`
  already do (#206 withholds a foreign shared server's *load state* from the caller); the ledger row
  is the operator's own record, and #133 keeps null-server rows out of the per-server views a foreign
  owner reads, so an id here says nothing another account is owed.
* **its vocabulary is shared, not invented.** `gap_reason` (#234) keeps answering "why was a host with
  no such route asked?", which is a different question from "why were there no candidates"; a route
  refusal reuses #327's own source names rather than a second spelling of "no such route", which is
  what `proxy/route_gaps.py`'s module doc says must not happen.

The string is ordered by reason and then by server id, so a fleet that refuses the same request the
same way writes the *same* note. That is what makes Analytics' group-by-note useful: a storm of
identical admissions collapses into one row of the aggregate instead of thousands of near-identical
strings.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# The reason codes, one per admission rule that can take a host out of the candidate list. Each is
# spelled once, here, so the note and the analytics group-by cannot drift apart.
CAPABILITY = "capability"  # #64: the host answered `false` to a flag this request needs
ROUTE = "route"  # #327/#330: a trusted verdict rules this surface out on that host
GAP_MEMORY = "gap_memory"  # #233: this process already knows that host has no such route
LOAD_FAILED = "load_failed"  # #312: its last load attempt failed and the window is still running
SWAP_COOLDOWN = "swap_cooldown"  # #333: serving this would mean a swap the cooldown forbids
AVAILABILITY = "availability"  # #99: the server's availability mode blocks that model
PROTOCOL = "protocol"  # #192: that server's wires do not speak this request's dialect
NOT_ADVERTISED = "not_advertised"  # no row for that model id: nothing advertises it
# #1186's ruling: a federated host is a candidate only for a caller that named its `<handle>/` prefix.
# A row exists and advertises the id; the request did not ask for that peer, so the exclusion is stated
# rather than left as "nothing has this model".
PEER_UNNAMED = "peer_unnamed"
OFFLINE = "offline"  # #32/#33: degraded, disconnected, or switched off by hand. #938: the hand switch
# writes `offline(disabled)` — the code stays one, so the note's grouping is untouched, and the gate that
# fired rides in parentheses beside it.
TRIPPED = "tripped"  # #556/#1111: the dispatch-path engine trip is open, so no attempt was made
OWNER_PARKED = "owner_parked"  # #292: its owner's account is deactivated or tombstoned
NOT_SHARED = "not_shared"  # §6.5/#141/#208: this key is not granted that server
BLACKLISTED = "blacklisted"  # #691: this caller's routing opt-out rules the server out, whoever owns it
QUEUE_FULL = "queue_full"  # #314: the host was at its cap and its queue
WARMING = "warming"  # #103: held out by the warm gate — loading, or its probe just failed
QUEUE_TIMEOUT = "queue_timeout"  # 504: the wait on that host ran out
# #616: not the queue's clock and not the machine's — the request's own ceiling (`request_timeout_s`) ran
# out, so the router ended the wait. Named apart from QUEUE_TIMEOUT because the two windows end walks for
# different reasons: that one means the line never freed, this one means the caller's total patience was
# spent, queue wait and every attempt together.
REQUEST_TIMEOUT = "request_timeout"
SERVER_OFFLINE = "server_offline"  # that host died, or was switched off (#406), while this waited
# `models.CLIENT_CANCELLED` is the same string for the row's `error_class` (#322); this one is the
# reason beside it, named apart so a reader cannot confuse the class of a row with the rule that
# produced a note.
CANCELLED = "client_cancelled"

# Render order: the reasons that mean "there was no candidate" first, because they are the answer to
# the question this column exists for, then the ones that mean "a candidate existed and admission
# declined it". Within a reason, server ids ascending.
_ORDER: tuple[str, ...] = (
    CAPABILITY, ROUTE, GAP_MEMORY, LOAD_FAILED, SWAP_COOLDOWN, AVAILABILITY, PROTOCOL,
    PEER_UNNAMED, NOT_ADVERTISED, OFFLINE, TRIPPED, OWNER_PARKED, NOT_SHARED, BLACKLISTED, QUEUE_FULL,
    WARMING, QUEUE_TIMEOUT, REQUEST_TIMEOUT, SERVER_OFFLINE, CANCELLED,
)
_RANK = {reason: i for i, reason in enumerate(_ORDER)}


def _rank(reason: str) -> int:
    """Order a reason by its code, ignoring the detail a caller appends to it.

    Two reasons carry their evidence in parentheses — `capability(tools,vision)` and
    `route(origin-answer)` — and those suffixes must not change where the reason sorts, nor split one
    rule into two positions in the note.
    """
    return _RANK.get(reason.split("(", 1)[0], len(_ORDER))


# The column's bound. A note is a sentence for a person to read on the Requests page, not a dump: the
# exclusions it describes are at most one line per server, and the fleet is small. Truncation is
# stated in the string rather than silently cut, so a reader knows the list went on.
MAX_NOTE_CHARS = 240

# #609's bound, on the machine-only view (`ids_for`): a hop list is a ledger column, not prose, so it is
# sized to what a row can carry — server ids are short integers, and a hop past more machines than this
# says the fleet is far larger than the column needs to name for the question "which machines" to be
# answerable. Truncation is stated the same way the note states it.
MAX_ID_LIST_CHARS = 64


@dataclass
class AdmissionTrace:
    """Per-request collection of the hosts admission ruled out, and why (#341).

    Owned by the request and passed *down* into eligibility, which appends as it filters; the refusal
    site asks it for the string. Diagnostic re-reads (`_unavailable_error`, `_every_host_denied`,
    `_every_route_absent`) are deliberately given no trace: they re-derive the same hosts with
    `require_live=False` in order to decide which refusal to answer, and recording that second look
    would write the same exclusion twice and mix "unavailable" into a note about a live fleet.
    """

    entries: list[tuple[int, str]] = field(default_factory=list)

    def exclude(self, server_id: int | None, reason: str) -> None:
        """Remember that this host was ruled out for this request, once.

        Duplicate pairs are dropped: eligibility can consult the same server on two branches of one
        resolution (a pinned model and a profile member), and a reason stated twice is not a stronger
        reason — it would only make the note vary between two requests that were refused identically.
        """
        if server_id is None:
            return  # a synthesized candidate has no row to name (#227's placeholder)
        pair = (server_id, reason)
        if pair not in self.entries:
            self.entries.append(pair)

    def kept(self, server_id: int | None) -> None:
        """Forget every exclusion of a host that turned out to be a candidate after all.

        A virtual model pool asks its members one at a time, so one server can be ruled out for an
        early entry and survive on a later one; leaving the early exclusion in the note would blame a
        host this request could have been served by (#341's "no verdict the router did not earn").
        """
        if server_id is None:
            return
        self.entries = [pair for pair in self.entries if pair[0] != server_id]

    def reason_codes(self) -> list[str]:
        """The distinct reason **codes**, in render order — the shape a test or a reader wants to
        check. A code that carried evidence in parentheses reports the code, because which rules
        fired is the question; the note itself keeps the evidence."""
        return sorted({reason.split("(", 1)[0] for _sid, reason in self.entries}, key=_rank)

    def ids_for(self, reason: str) -> str | None:
        """The ids ruled out for one reason code, in the order `render` puts them, or ``None``.

        #609: the machine-only view of one exclusion, for a column that records a fact a whole-note
        string would over-describe. #314's hop is the case — `queue_full` exclusions on a row that was
        then **served** have no refusal to belong to, so the note is not written there, and what the
        row needs is the list of machines the walk walked past.

        Same render order as the note (reason rank, then id ascending) so one admission writes one
        string and the Analytics group-by collapses repeated admissions the same way #341's note does.
        Bounded at `MAX_ID_LIST_CHARS`, with the remainder stated as `(+N more)` rather than silently
        cut. ``None`` when nothing was excluded for that reason: #66's absent-is-not-a-value, and the
        difference between "no hop happened" and "a hop past zero machines", which is not a fact.
        """
        wanted = [sid for sid, code in sorted(self.entries, key=lambda p: (_rank(p[1]), p[0]))
                  if code.split("(", 1)[0] == reason]
        if not wanted:
            return None
        parts: list[str] = []
        for sid in wanted:
            piece = str(sid)
            rest = len(wanted) - len(parts) - 1
            candidate = " ".join([*parts, piece]) + (f" (+{rest} more)" if rest else "")
            if parts and len(candidate) > MAX_ID_LIST_CHARS:
                break
            parts.append(piece)
        dropped = len(wanted) - len(parts)
        text = " ".join(parts)
        if dropped:
            suffix = f" (+{dropped} more)"
            text = text[: max(0, MAX_ID_LIST_CHARS - len(suffix))] + suffix
        return text[:MAX_ID_LIST_CHARS]

    def render(self) -> str | None:
        """`server_id:reason` pairs, ordered, or ``None`` when nothing was excluded (#66).

        Bounded at `MAX_NOTE_CHARS`; when pairs have to be dropped the remainder is stated as
        `(+N more)` inside the bound, so truncation is visible rather than silent. An unknown reason
        sorts last rather than raising: a note is never worth breaking a refusal over.
        """
        if not self.entries:
            return None
        ordered = sorted(self.entries, key=lambda p: (_rank(p[1]), p[0]))
        parts: list[str] = []
        for server_id, reason in ordered:
            piece = f"{server_id}:{reason}"
            rest = len(ordered) - len(parts) - 1
            candidate = " ".join([*parts, piece]) + (f" (+{rest} more)" if rest else "")
            # The first pair always goes in — a note that says nothing is worse than a long one — and
            # the final slice bounds even that.
            if parts and len(candidate) > MAX_NOTE_CHARS:
                break
            parts.append(piece)
        dropped = len(ordered) - len(parts)
        text = " ".join(parts)
        if dropped:
            suffix = f" (+{dropped} more)"
            text = text[: max(0, MAX_NOTE_CHARS - len(suffix))] + suffix
        return text[:MAX_NOTE_CHARS]


# The note's grammar, read back. One pair per piece (`7:load_failed`), and a trailing `(+N more)`
# when the bound cut the list short. That marker contains a space, so it is searched for across the
# string rather than matched piece by piece. A reason may carry its evidence in parentheses, so the
# code is what sits before the first `(` — the same folding `_rank` and `reason_codes` apply.
_PAIR = re.compile(r"^(\d+):(\S+)$")
_TRUNCATED = re.compile(r"\(\+(\d+) more\)")


def parse_note(note: str | None) -> tuple[list[tuple[int, str]], int]:
    """Read a rendered note back into `(server_id, code)` pairs, plus how many the bound dropped.

    `render` above writes this string; this is the other half of the same grammar, and it lives
    beside it so a report cannot invent its own split and drift from what the router actually wrote.
    Two rules keep the read honest:

    * the **dropped count is returned, not swallowed**. A truncated note names the first few hosts
      only, so a caller that treated it as the whole list would blame machines it happens to have
      seen, and a caller that ignored the marker could not say whether the rest was attributed.
      Everything before the marker is the pair list; nothing after it is a pair.
    * a piece that is not a pair is **skipped rather than an error**. The note is a record written on
      a refusal path; reading it back must never be the thing that breaks a report over it.

    Reasons come back folded to their code, so `capability(tools,vision)` reads as `capability` —
    which code fired is the question a reader asks, and the evidence stays in the string.
    """
    if not note:
        return [], 0
    cut = _TRUNCATED.search(note)
    dropped = int(cut.group(1)) if cut is not None else 0
    body = note[:cut.start()] if cut is not None else note
    pairs: list[tuple[int, str]] = []
    for piece in body.split():
        pair = _PAIR.match(piece)
        if pair is None:
            continue
        pairs.append((int(pair.group(1)), pair.group(2).split("(", 1)[0]))
    return pairs, dropped
