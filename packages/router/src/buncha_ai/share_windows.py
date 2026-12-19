"""Sharing windows: the weekly schedule that decides **when** a server is shared (#693).

The maintainer's ruling of 2026-12-13 (comment 23305, option A) chose the shape: *"a simple weekly
schedule — one or more windows per weekday, evaluated at admission"*, stated the way the ask stated it
("shared only 09:00–17:00 Mon–Fri"), with cron explicitly rejected — *"an arbitrary expression is a
scheduling engine wearing a sharing toggle's clothes"*. The follow-up ruling of 2026-12-14 (comment 24662)
settled the four policy holes that ruling left: the owner states a window in **their own local time**, the
router stores **UTC** and renders back to the **viewer's** local time; an admin editing another account's
schedule may narrow it only, where narrowing means **every minute shared by the new schedule was already
shared** by the old one; an out-of-window refusal reuses `not_shared` rather than widening the refusal
vocabulary; and the schedule round-trips through the config document under that same subset rule.

So this module is two ideas and no more.

**A schedule is a set of minutes.** Seven days times 1440 of them is 10,080, which fits in one Python
integer, so "is it shared right now" is a bit test and "does the new schedule share anything the old one
did not" is `new & ~old == 0`. That is not a micro-optimisation: the second question is asked on every
admin edit and every config import, and any representation that answers it by comparing window lists has
to discover that `{Mon 09:00-12:00, Mon 11:00-17:00}` shares more than `{Mon 09:00-11:00}`. A bitmask
cannot get that wrong, and it makes the overlapping windows the ruling allows free.

**A schedule refines the share check; it is not a second gate.** `proxy/eligibility.py::authorized_servers`
is the one place that already answers "may this caller route to this server", and it is consulted by the
walk, the model listing, and the admin pages that list what a caller may use. The window is tested there,
so an out-of-window server is missing from the listing exactly as an unshared one is (the ruling's point 3,
that a badge must never claim a sharing that is not active when it is read) and the refusal is the one this
door already gives: `not_shared`. Whether a request **inside** a window is a first-time share or the end of
a gap is an owner's fact, shown on the owner's page, and 24662 ruled it is not worth a caller-visible code.

Two consequences of "store UTC" that belong in the open, because the ruling chose the representation and
the cost follows from it:

* **A window is a fixed UTC interval, not a local one held open across a DST change.** An owner in
  Australia/Sydney who saves "20:00–23:00" in November gets the UTC interval that *was* 20:00 Sydney time
  when they saved it, and it stays there through April. The UI renders stored windows in the viewer's own
  time, so what the owner sees is honest; what they may not notice is that it drifted. The save form says
  the schedule is stored in UTC, in those words.
* **The empty schedule means always shared at the door**, which is what every server that has never had a
  window means today: `[]` is not "never", it is "no schedule", so deploying this changes no fleet's
  behaviour. The one place that reads it the other way is #141's narrowing gate, where ruling 24662 ¶2's
  parenthetical ("the first window on a server that had none is widening") is only true if having none
  means having nothing to narrow from — see :func:`narrowing_ok` for why the two readings are a ruling
  rather than a slip.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MINUTES_IN_DAY = 24 * 60
MINUTES_IN_WEEK = 7 * MINUTES_IN_DAY

#: What "no schedule" shares: every minute of the week. Used by both the admission test and the
#: narrowing gate, so one value cannot mean "always" at one and "never" at the other.
FULL_WEEK_MASK = (1 << MINUTES_IN_WEEK) - 1

#: The one cap on a schedule's size. The ruling's examples are business hours and weekends, which need
#: five windows; 35 is "five windows per weekday" with room, and what it actually bounds is a document
#: people hand-edit and an admin replay — a stored blob of 100,000 windows is a storage and parse cost
#: with no reader it serves. Ruled nowhere, so it is a stated default rather than a decision.
MAX_WINDOWS = 35

#: `Monday == 0`, matching `datetime.weekday()` so the mask and the calendar agree without a table.
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class WindowError(ValueError):
    """A schedule that cannot be stored, with the message a 422 sends.

    Raised rather than returned because both callers want the same thing — refuse the write, name the
    reason — and the admin layer turns it into `HTTPException(422, str(exc))`.
    """


@dataclass(frozen=True)
class ShareWindow:
    """One recurring weekly window: `days` in Mon=0 order, `start`/`end` as minutes of a UTC day.

    `end` is **exclusive**, so a minute is shared by exactly one of two windows that meet at 17:00, and
    two windows that meet do not overlap on a minute nobody can see. `end <= start` **wraps past UTC
    midnight** — the ruling leaves this to the builder, and a refusal would make "20:00–02:00 nights"
    unstorable, which is a real shape of a sharing policy and not an error worth making an operator
    re-derive. `start == end` is the same wrap with nothing taken off the end: twenty-four hours from its
    start, which is how "all day" is written when `24:00` is not a time the parser accepts.
    """

    days: tuple[int, ...]
    start: int
    end: int

    def spans_whole_day(self) -> bool:
        """Whether this window is the 24-hour wrap (`start == end`)."""
        return self.start == self.end

    def to_payload(self) -> dict[str, Any]:
        return {
            "days": list(self.days),
            "start": _minutes_to_hhmm(self.start),
            "end": _minutes_to_hhmm(self.end),
        }


def _minutes_to_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _hhmm_to_minutes(value: Any, *, field: str) -> int:
    """Parse `"HH:MM"` into minutes of a day. Only whole minutes: a sharing schedule finer than that
    is not what the ruling described, and a `start_minute` integer on the wire invites off-by-60 bugs."""
    if isinstance(value, int):
        # Tolerated on the wire because the router's own config documents have always carried both spellings
        # for time-of-day; refused above a day so a `16:00`-as-seconds mistake cannot pass.
        if 0 <= value < MINUTES_IN_DAY:
            return value
        raise WindowError(f"Sharing window {field} must be HH:MM or minutes of a day (0-1439).")
    if isinstance(value, str):
        parts = value.strip().split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            hh, mm = int(parts[0]), int(parts[1])
            if hh < 24 and mm < 60:
                return hh * 60 + mm
    raise WindowError(f"Sharing window {field} must be a 24-hour HH:MM time (for example \"09:00\").")


def parse_windows(raw: str | None) -> list[ShareWindow]:
    """Read the stored JSON into windows, tolerating anything unreadable as **no schedule**.

    Deliberately forgiving in one direction only: a malformed blob cannot lock a fleet out of its own
    sharing, because the safe reading of "nobody knows what this said" is the behaviour every server had
    before this feature, which is *always shared within its scope*. Refusing to route because a column
    failed to parse would turn a data fault into an outage, and #66's rule for an unattributable value
    (keep the older, plainer behaviour) says the same thing.
    """
    if not raw or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[ShareWindow] = []
    for item in data:
        try:
            out.append(_window_from_payload(item))
        except WindowError:
            continue  # unreadable entry: no schedule for that one, not a locked-out fleet
    return out


def _window_from_payload(item: Any) -> ShareWindow:
    if not isinstance(item, dict):
        raise WindowError("Each sharing window is an object with days, start and end.")
    days = item.get("days")
    if not isinstance(days, list) or not days:
        raise WindowError("Each sharing window needs at least one day (0 = Monday through 6 = Sunday).")
    if any(not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6 for d in days):
        raise WindowError("Sharing window days must be integers 0 (Monday) to 6 (Sunday).")
    return ShareWindow(
        days=tuple(sorted(set(days))),
        start=_hhmm_to_minutes(item.get("start"), field="start"),
        end=_hhmm_to_minutes(item.get("end"), field="end"),
    )


def windows_from_form(on: Any, day_values: list[str], starts: list[str],
                      ends: list[str]) -> list[ShareWindow]:
    """The settings form's rows as windows, in the viewer's own clock (the caller shifts them to UTC).

    The form is a repeating set of rows, each one seven day ticks plus a start and an end. FastAPI binds
    the three kinds as three lists — the tick's *value* carries its row (`"3:1"`), and the two time inputs
    arrive in document order, so index *i* of each list is row *i*. That is why the row number travels in a
    value rather than in a field name: `Form(...)` parameters are declared statically and a page cannot
    declare a name per row when JavaScript adds rows.

    Refuses rather than drops, which is the opposite of `parse_windows`. A form row the router cannot read
    is a human mid-edit, not a corrupt column: dropping it would store a schedule narrower than the one the
    owner was looking at, and a schedule that lost a window in transit is a machine that stops sharing hours
    its owner thinks are open. (A *blank* row — no days, no times — says nothing and is skipped, because
    every card renders one spare row for the next window.)

    `on` is the card's "share only during these hours" checkbox. Unchecked means the form is saying *no
    schedule*, which is `[]` and not `None`: the field was very much present.
    """
    if not on:
        return []
    if len(starts) != len(ends):
        raise WindowError(
            "Sharing hours arrived incomplete "
            f"({len(starts)} start times against {len(ends)} end times); reload the page and try again."
        )
    days_by_row: dict[int, set[int]] = {}
    for value in day_values:
        row_text, sep, day_text = str(value).partition(":")
        if not sep:
            raise WindowError("Sharing hours arrived malformed; reload the page and try again.")
        try:
            row, day = int(row_text), int(day_text)
        except ValueError:
            raise WindowError("Sharing hours arrived malformed; reload the page and try again.") from None
        if not 0 <= day <= 6:
            raise WindowError("Sharing hours arrived malformed; reload the page and try again.")
        days_by_row.setdefault(row, set()).add(day)

    windows: list[ShareWindow] = []
    for index, (start_text, end_text) in enumerate(zip(starts, ends, strict=True)):
        days = sorted(days_by_row.pop(index, set()))
        start_text, end_text = str(start_text).strip(), str(end_text).strip()
        if not start_text and not end_text and not days:
            continue
        where = f"Sharing hours window {index + 1}"
        if not days:
            raise WindowError(f"{where} has times but no day chosen.")
        if not start_text or not end_text:
            raise WindowError(f"{where} has days chosen but no start and end time.")
        windows.append(ShareWindow(
            days=tuple(days),
            start=_hhmm_to_minutes(start_text, field=f"row {index + 1} start"),
            end=_hhmm_to_minutes(end_text, field=f"row {index + 1} end"),
        ))
    if days_by_row:
        # Ticks on a row with neither time: the spare row, half-filled, or a hand-built form naming a row
        # that was never rendered. Same refusal as a row missing one time — an owner who ticked Monday meant
        # a window, and silently ignoring it is the mistake this function exists not to make.
        raise WindowError(f"Sharing hours window {min(days_by_row) + 1} has days chosen "
                          "but no start and end time.")
    error = validate_windows(windows)
    if error is not None:
        raise WindowError(error)
    return windows


def validate_windows(windows: list[ShareWindow]) -> str | None:
    """A 422-ready message for a schedule that will not be accepted, or `None` when it is fine.

    The empty list is valid — that is "no schedule". Beyond the shape checks the parser already applies,
    only the size cap is refused. An **empty window** (`start == end`) is kept, and reads as twenty-four
    hours from its start: a wrap is what that pair means here (see `ShareWindow`), which is what makes
    "shared all day" storable at all. A window with no day is refused by the parser rather than dropped: on
    every surface this feature reads, a window that disappears is a schedule that shares more than its
    author wrote (`windows_from_form` and `config_io._is_share_window_list` are the two doors).
    """
    if len(windows) > MAX_WINDOWS:
        return (
            f"A sharing schedule may hold at most {MAX_WINDOWS} windows "
            f"(received {len(windows)}); widen a window rather than adding more."
        )
    return None


def parse_window_payloads(items: Any) -> list[ShareWindow]:
    """Validate an API/config payload of windows, raising `WindowError` on the first bad one."""
    if items is None:
        return []
    if not isinstance(items, list):
        raise WindowError("Sharing windows must be a list of {days, start, end} objects.")
    windows = [_window_from_payload(item) for item in items]
    error = validate_windows(windows)
    if error is not None:
        raise WindowError(error)
    return windows


def windows_payload_ok(items: Any) -> bool:
    """Whether a payload is a storable schedule, answered as a boolean rather than as an exception.

    The import door needs the question in this form: #658's rule is that a config document is refused
    **whole** before any entry is applied, because a half-applied document and a router that will not
    start were both measured on 2026-12-11. A door that catches `WindowError` per field is the same
    check, so this is that catch with a name, and it keeps the rules — the day numbering, the `HH:MM`
    spelling, the window cap — in this module rather than duplicated by whoever asks next.
    """
    try:
        parse_window_payloads(items)
    except (WindowError, TypeError):
        return False
    return True


def json_from_payload(items: Any) -> str:
    """Validate a payload of windows and serialise it for storage, in one step.

    Every write surface wants this: the REST body, the settings form, and a config entry all carry the
    same `[{days, start, end}, …]` shape, and a surface that parsed it one way and stored it another is
    how a schedule starts lying. `WindowError` is the caller's 422 or import skip.
    """
    return dump_windows(parse_window_payloads(items))


def payloads_of(raw: str | None) -> list[dict[str, Any]]:
    """A stored blob as JSON-ready payloads, for `ServerOut` and for the config export.

    Reads through `parse_windows`, so an unreadable entry is absent from the answer rather than a
    crash in an admin page: what a page shows must never be stricter than what the door enforces.
    """
    return [window.to_payload() for window in parse_windows(raw)]


def dump_windows(windows: list[ShareWindow]) -> str:
    """Serialise a schedule for storage, in a stable order so an unchanged re-save writes the same blob."""
    ordered = sorted(windows, key=lambda w: (w.days[0], w.start, w.end))
    return json.dumps([w.to_payload() for w in ordered], separators=(",", ":"))


def mask_of(windows: list[ShareWindow]) -> int:
    """The set of minutes of a UTC week a schedule shares, as one integer (bit 0 = Mon 00:00 UTC)."""
    mask = 0
    for window in windows:
        if window.end > window.start:
            mask |= _span_mask(window.days, window.start, window.end)
        else:  # wraps past UTC midnight: the rest of each listed day, plus the head of the next one
            mask |= _span_mask(window.days, window.start, MINUTES_IN_DAY)
            mask |= _span_mask(tuple((d + 1) % 7 for d in window.days), 0, window.end)
    return mask


def _span_mask(days: tuple[int, ...], start: int, end: int) -> int:
    if end <= start:
        return 0
    span = ((1 << (end - start)) - 1) << start
    mask = 0
    for day in days:
        mask |= span << (day * MINUTES_IN_DAY)
    return mask


def mask_at(at: datetime) -> int:
    """The single minute of the UTC week that `at` falls in, as a mask.

    A naive `datetime` is read as UTC, which is what this router stores everywhere (`utcnow`), so a caller
    handing over a stored timestamp does not have to think about it.
    """
    moment = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    return 1 << (moment.weekday() * MINUTES_IN_DAY + moment.hour * 60 + moment.minute)


def shared_now(raw: str | None, at: datetime | None = None) -> bool:
    """Is a server with this stored schedule shared at this instant? An empty schedule is always shared.

    This runs inside `authorized_servers`, which the walk calls per request and the model listing calls per
    page, so the schedule's mask is memoised per stored blob (`_mask_cached`): a fleet's schedules change on
    an operator's edit, not per request, and re-parsing a window list for every candidate of every request
    is a cost this feature does not deserve.
    """
    if not raw:
        return True
    return bool(_mask_cached(raw) & mask_at(at or datetime.now(UTC)))


@lru_cache(maxsize=256)
def _mask_cached(raw: str) -> int:
    """The minutes a stored blob shares, kept for the last few dozen distinct blobs.

    Same reading as `_shared_mask` — an unreadable or empty blob shares the whole week — because the
    admission door and the admin narrowing gate must not disagree about what one value means. Cache
    misses are the common case only when schedules are being edited, which is the one moment its
    staleness must not matter: an edit that rewrites a server's blob lands in a fresh key rather than a
    stale one, so nothing here needs a timer.
    """
    windows = parse_windows(raw)
    return FULL_WEEK_MASK if not windows else mask_of(windows)


def _shared_mask(raw: str | None) -> int:
    """The minutes a stored schedule shares, reading **no schedule** as the whole week.

    `[]` means "always shared within its scope" — that is what every server that has never had a window
    does today — so the comparison a narrowing test needs is against the full 10,080 minutes, not against
    zero. Reading the empty schedule as *nothing shared* instead would make the same value mean "always"
    at admission and "never" in the admin gate, which is the sort of pair that only shows up as somebody's
    403.
    """
    return FULL_WEEK_MASK if not raw else _mask_cached(raw)


#: The stored values that mean "no window has ever been drawn on this server", as opposed to a blob this
#: router cannot read. The two fail differently — see :func:`has_no_schedule`.
_NO_SCHEDULE = frozenset({"[]", "null"})


def has_no_schedule(raw: str | None) -> bool:
    """Is this stored value *no schedule at all* (absent, blank, `[]`, `null`)?

    Deliberately narrower than :func:`parse_windows` returning nothing: an unreadable blob is not "no
    schedule", it is "a schedule nobody can read", and #66 keeps its company — the door reads it as
    always shared and #141's gate reads it the same way, so a data fault costs a server its protection
    but never costs an administrator the ability to repair it.
    """
    return not raw or not raw.strip() or raw.strip() in _NO_SCHEDULE


def narrowing_ok(old_raw: str | None, new_raw: str | None) -> bool:
    """#141's rule for a schedule: the new one may share no minute the old one did not (ruling 24662 ¶2).

    *"the new schedule is allowed only if every minute it shares was already shared under the previous
    schedule"* — a comparison on minutes rather than on window lists, which is what makes an overlapping
    pair narrow correctly: `{Mon 09-12, Mon 11-14}` shares through 14:00, so proposing `Mon 09-15` widens
    even though every proposed window "looks like" one that was already there.

    Two consequences are the kind an operator meets first, and both are the ruling's own words:

    * **Deleting a schedule is widening** — `[]` shares every minute, including the ones the deleted windows
      held closed — so an admin cannot open a window set to always by editing somebody else's server.
    * **A server that has no schedule has nothing to narrow**, so an administrator may leave it alone and
      nothing else: *"Anything that adds shared time — including the first window on a server that had
      none — is widening and answers 403."* Drawing a first window is its owner's act, and the owner is
      never asked this question at all, because `sharing_widen_check` answers for the owner's own server
      before this runs.

    Read both sides by the door's rule and the second bullet looks like a contradiction, and that
    contradiction is what #693's review caught: `[]` shares the whole week there, so a first window reads
    as a cut. The gate is where the ruling's wording wins, and it wins by naming the case rather than by
    reading one stored value two ways — which is why an empty-to-empty edit stays the no-op it should be,
    and why #693's reading 1 (an empty column cannot shut a deployed fleet's sharing) is untouched.
    """
    if has_no_schedule(old_raw):
        return has_no_schedule(new_raw)
    old_mask, new_mask = _shared_mask(old_raw), _shared_mask(new_raw)
    return (new_mask & ~old_mask) == 0


def shift_to_utc(windows: list[ShareWindow], tz_name: str | None, *, offset_minutes: int | None = None,
                 at: datetime | None = None) -> list[ShareWindow]:
    """Convert windows an owner stated in **their** clock into the same instants in UTC (ruling 24662 ¶1).

    The offset is the one that zone is on *now* (or at `at`), which is what makes a saved window a fixed
    UTC interval: a zone that shifts its clock keeps the saved interval and so moves relative to the
    owner's wall clock. That is the ruling's stated trade — *"the server should work in UTC"* — and the
    module docstring is where the consequence is written down rather than left for an operator to find.

    An unknown or absent zone is not an error: a browser that reports nothing has UTC as its meaning, and
    the router must not refuse a save because a client hid its clock settings.

    `offset_minutes` is the browser's own numeric offset, and it is what the settings form sends beside the
    zone name. It is the fallback when the name cannot be resolved — and the fallback matters, because a
    browser that reports a name this router's tz database does not know would otherwise store the wall-clock
    times it was handed **as UTC**, moving the owner's window by hours on the next render. A saved schedule
    that quietly slides is the failure mode #693 exists to avoid, so the second reading is kept rather than
    the name being trusted absolutely. Offsets outside UTC±14:00 (the real range, with slack) are ignored
    along with the name: a shift that large is a corrupted form, not a zone, and a corrupted form is not a
    reason to move somebody's hours.
    """
    if not windows:
        return windows
    delta: int | None = None
    if tz_name:
        try:
            delta = int(ZoneInfo(tz_name).utcoffset(at or datetime.now(UTC)).total_seconds() // 60)
        except (ZoneInfoNotFoundError, ValueError, OverflowError):
            delta = None
    if delta is None and offset_minutes is not None and abs(offset_minutes) <= 14 * 60:
        delta = int(offset_minutes)
    if not delta:
        return windows
    return [_shift_window(w, delta) for w in windows]


def _shift_window(window: ShareWindow, delta_minutes: int) -> ShareWindow:
    """Move a window by `-delta` minutes: a UTC+10 wall clock reads 10:00 where UTC reads 00:00.

    The day labels follow the **start** minute, which is what keeps a window that wraps past local
    midnight wrapping past UTC midnight too — its length is unchanged by a uniform shift, so the only thing
    that can move is which UTC day its first minute lands on. Floor division is the whole trick: shifting
    01:00 in Auckland (UTC+13) goes back into the previous UTC day, and shifting 01:00 in New York
    (UTC-5) forward does not.
    """
    shifted_start = window.start - delta_minutes
    day_shift = math.floor(shifted_start / MINUTES_IN_DAY)
    return ShareWindow(
        days=tuple(sorted({(d + day_shift) % 7 for d in window.days})),
        start=shifted_start % MINUTES_IN_DAY,
        end=(window.end - delta_minutes) % MINUTES_IN_DAY,
    )


def describe(raw: str | None) -> str:
    """One readable line for a badge's tooltip or a flash: what the schedule says, in UTC."""
    windows = parse_windows(raw)
    if not windows:
        return "no schedule: shared whenever its sharing scope allows"
    parts = []
    for window in sorted(windows, key=lambda w: (w.days[0], w.start)):
        days = _describe_days(window.days)
        # `start == end` is the 24-hour wrap, and "00:00-00:00" reads like a mistake in the audit line
        # this string exists to make readable. It is not printed as `24:00`, which is the spelling the
        # parser refuses, so an operator who copies the line back into a document is refused rather than
        # silently storing something else.
        parts.append(f"{days} all day UTC" if window.spans_whole_day()
                     else f"{days} {_minutes_to_hhmm(window.start)}-{_minutes_to_hhmm(window.end)} UTC")
    return "; ".join(parts)


def _describe_days(days: tuple[int, ...]) -> str:
    if set(days) == set(range(5)):
        return "Mon-Fri"
    if set(days) == {5, 6}:
        return "Sat-Sun"
    if set(days) == set(range(7)):
        return "every day"
    return ",".join(DAY_NAMES[d] for d in days)


__all__ = [
    "DAY_NAMES",
    "FULL_WEEK_MASK",
    "MAX_WINDOWS",
    "MINUTES_IN_DAY",
    "MINUTES_IN_WEEK",
    "ShareWindow",
    "WindowError",
    "describe",
    "dump_windows",
    "has_no_schedule",
    "json_from_payload",
    "mask_at",
    "mask_of",
    "narrowing_ok",
    "parse_window_payloads",
    "parse_windows",
    "payloads_of",
    "shared_now",
    "shift_to_utc",
    "validate_windows",
    "windows_from_form",
    "windows_payload_ok",
]
