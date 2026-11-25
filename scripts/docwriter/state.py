"""Which strings a reader has already checked, and where that claim lives (#457).

The claim sits next to the string it is about, in the comment syntax that file already uses:

    {# copy ok f3a91 #456 #}        templates
    # copy ok 7c2de #456            python
    <!-- copy ok 21fe9 #456 -->     markdown

Three fields, and each one answers a different question. ``ok`` means rewritten and reviewed, ``keep``
means read and deliberately left as it stands — both mean *a reader has been here*, which is the whole
reason the marker exists: a second pass over a page must not re-ask for text somebody already reviewed.
The fingerprint is a short hash of the prose that was reviewed, and it is what makes the claim fail safe:
a string edited by hand since then is `drift`, not `ok`. The ticket is where the argument and the
before/after wording live, so a reader can check the decision without asking anyone.

A sidecar ledger was rejected in #457, and the reasons are worth keeping next to the code that replaced
it: these strings have no stable id (a template node has no name, a line number moves with every edit, a
dict key exists only for settings), a ledger does not survive a file rename, and it is one more file for
two agents to conflict over. The marker *is* the id, it survives renames, and it puts "this prose was read,
in #456" inside the diff a human has to read in order to review the change.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

# The whole progress answer, and the only states a report may print. `markup` is not a judgment about the
# English: it means nothing is left to read once the protected spans are lifted, so nobody is asked to
# rewrite a `{{ X }}` placeholder.
STATES = ("todo", "ok", "keep", "drift", "markup")
VERDICTS = ("ok", "keep")

# 5 hex characters: 1 in a million to collide, which is not a decision worth a longer comment on 379 lines.
# A collision would hide a hand edit, and a hand edit that stays hidden is the failure this exists for, so
# the comparison is exact and the length is written down where it can be argued with.
FP_CHARS = 5

# `copy ok f3a91 #456` inside whichever comment syntax the file uses. The delimiters deliberately do not
# matter here: `{# … #}`, `# …` and `<!-- … -->` all carry the same payload, and requiring one syntax per
# file kind is `nodes`' business, not the marker's.
_MARKER_RE = re.compile(r"\bcopy\s+(ok|keep)\s+([0-9a-f]{5})(?:\s+#(\d+))?")

# Lines that may sit between a marker and the string it reviews. Anything else is a line of text or code
# belonging to a different string, and stops the search — otherwise the marker above entry A would be
# inherited by entry B sitting two lines below it.
_COMMENT_STARTS = ("#", "{#", "<!--", "/*", "//")


@dataclass(frozen=True)
class Marker:
    """The reviewed-state claim found beside a string."""

    verdict: str
    fingerprint: str
    ticket: int | None = None

    def __str__(self) -> str:
        return f"{self.verdict} {self.fingerprint}" + (f" #{self.ticket}" if self.ticket else "")


def normalise(text: str) -> str:
    """The prose as the fingerprint sees it: one line, single-spaced.

    Re-wrapping a paragraph in place — the kind of formatting edit a formatter or a line-width change
    makes — must not reopen a reviewed string, so the fingerprint is taken over the collapsed text.
    """
    return " ".join(text.split())


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()[:FP_CHARS]


def marker_in(comment: str) -> Marker | None:
    """The marker carried by one line of comment, if it carries one."""
    found = _MARKER_RE.search(comment)
    if found is None:
        return None
    ticket = found.group(3)
    return Marker(verdict=found.group(1), fingerprint=found.group(2),
                  ticket=int(ticket) if ticket else None)


def marker_above(lines: list[str], line: int, lookback: int = 4) -> Marker | None:
    """The marker that reviews the string starting at 1-based ``line``.

    Searched on the string's own line (a trailing comment) and the few lines above it, stopping at the
    first line that is neither blank nor a comment: markers are positional, and reading past a neighbour's
    text would hand one string another string's verdict.
    """
    for offset in range(lookback + 1):
        index = line - 1 - offset
        if index < 0:
            return None
        raw = lines[index]
        marker = marker_in(raw)
        if marker is not None:
            return marker
        stripped = raw.strip()
        if offset and stripped and not stripped.startswith(_COMMENT_STARTS):
            return None
    return None


def classify(text: str, marker: Marker | None, markup: bool = False) -> str:
    """One of :data:`STATES` for this string, given the marker beside it.

    ``markup`` says nothing is left to read once the protected spans are lifted — a `title="{{ X }}"`.
    No verdict is about that string, because there is no prose for any verdict to be about, and it is not
    a candidate either.
    """
    if markup:
        return "markup"
    if marker is None:
        return "todo"
    return marker.verdict if marker.fingerprint == fingerprint(text) else "drift"


def state_counts(rows) -> dict[str, int]:
    """``{state: count}`` over scan rows, in :data:`STATES` order — the progress metric (#458)."""
    counts = {state: 0 for state in STATES}
    for row in rows:
        counts[row.state] = counts.get(row.state, 0) + 1
    return {state: count for state, count in counts.items() if count}
