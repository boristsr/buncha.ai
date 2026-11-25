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

The claim is half of what sits beside a string. The other half, added by #460, is a **note**: a comment
saying what the copy is *for*, written by the agent that read the code so the next agent does not have to
work it out again.

    # copy note: Only read at boot: changing this needs a restart, which the boot-only card says once
    # copy note: for the whole group rather than per knob.
    # copy keep 7c2de #460
    "queue_wait_timeout_s": "How long a request may wait in a queue …",

Order matters, and it is the same order in every file kind: explanation, verdict, string. The note is part
of the reviewed unit — :func:`unit_fingerprint` hashes the prose *and* the note — because a reviewer's
verdict was about both, and that is what makes #460's rule mechanical: edit the explanation and the string
reopens as `drift` rather than keeping a verdict that was about something else.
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

# #460's explanation, filed beside the string: what the copy is *for*, written by the agent that read the
# code. It is its own comment, not a field of the claim — the note says what the string is for, the claim
# says somebody checked it, and either can change on its own. Every line of a note carries the prefix,
# which is what makes a multi-line note unambiguous: an unrelated comment sitting in the middle of the run
# is not swallowed into it.
_NOTE_PREFIX = "copy note"
_NOTE_RE = re.compile(r"^copy\s+note\b[:,]?\s*(.*)$")

# Opening and closing of a whole-line comment, in each syntax this tool writes into. The order matters:
# `{# … #}` before `#`, or a Jinja comment would be read as a Python one and keep its closing brace.
_COMMENT_PAIRS = (("{#", "#}"), ("<!--", "-->"), ("/*", "*/"), ("#", ""), ("//", ""))
# The sequence that would end a note's comment early, per file kind. A note containing it is refused rather
# than silently truncated, because a note that stops mid-sentence is worse than no note.
_COMMENT_CLOSERS = {".py": "", ".html": "#}", ".md": "-->"}

# The comment syntax each file kind already uses, for writing a marker as well as reading one. A marker is
# always a comment, which is what makes it safe to write into a live file: nothing a reader sees on the
# page, and nothing a template renders, changes because a string was reviewed. The template form is doubled
# in the source because `str.format` is what substitutes the payload — it renders as the Jinja comment
# `{# … #}`, and `{{# … #}}` in the file would be a syntax error in the template instead.
_COMMENT_FORMS = {".py": "# {payload}", ".html": "{{# {payload} #}}", ".md": "<!-- {payload} -->"}


@dataclass(frozen=True)
class Marker:
    """The reviewed-state claim found beside a string."""

    verdict: str
    fingerprint: str
    ticket: int | None = None

    def __str__(self) -> str:
        """The claim in the grammar :data:`_MARKER_RE` reads back: `copy ok 7c2de #456`."""
        return "copy " + self.verdict + " " + self.fingerprint + (f" #{self.ticket}" if self.ticket else "")


def normalise(text: str) -> str:
    """The prose as the fingerprint sees it: one line, single-spaced.

    Re-wrapping a paragraph in place — the kind of formatting edit a formatter or a line-width change
    makes — must not reopen a reviewed string, so the fingerprint is taken over the collapsed text.
    """
    return " ".join(text.split())


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()[:FP_CHARS]


def unit_fingerprint(text: str, note: str = "") -> str:
    """The hash of what a claim is about: the prose, *and* the explanation filed beside it (#460).

    The note belongs in the unit because the note is part of what the reviewer read and judged. It is also
    the cheapest way to make #460's other rule true: when the explanation changes, the hash changes, so the
    string reopens as `drift` instead of keeping a verdict that was about a different claim. An empty note
    hashes exactly as :func:`fingerprint` does, so nothing written before #460 reopens.
    """
    return fingerprint(text if not note.strip() else f"{text}\n{note}")


def marker_in(comment: str) -> Marker | None:
    """The marker carried by one line of comment, if it carries one."""
    found = _MARKER_RE.search(comment)
    if found is None:
        return None
    ticket = found.group(3)
    return Marker(verdict=found.group(1), fingerprint=found.group(2),
                  ticket=int(ticket) if ticket else None)


def marker_line(lines: list[str], line: int, lookback: int = 4) -> int | None:
    """The 0-based index of the line carrying the marker that reviews ``line``, if any does.

    Searched on the string's own line (a trailing comment) and the few lines above it, stopping at the
    first line that is neither blank nor a comment: markers are positional, and reading past a neighbour's
    text would hand one string another string's verdict.
    """
    index, offset = line - 1, 0
    while index >= 0:
        raw = lines[index]
        if _MARKER_RE.search(raw) is not None:
            return index
        if note_in(raw) is not None:
            # A note is part of the same block as the string below it (#460), so it does not eat the
            # lookback: the file order is note, claim, string, and a four-line explanation must not push
            # the claim out of reach and make a reviewed string look like a `todo` again.
            index -= 1
            continue
        stripped = raw.strip()
        if offset and stripped and not stripped.startswith(_COMMENT_STARTS):
            return None
        if offset > lookback:
            return None
        index, offset = index - 1, offset + 1
    return None


def marker_above(lines: list[str], line: int, lookback: int = 4) -> Marker | None:
    """The marker that reviews the string starting at 1-based ``line``."""
    index = marker_line(lines, line, lookback)
    return marker_in(lines[index]) if index is not None else None


def comment_body(line: str) -> str | None:
    """The text inside a line that is one whole comment, or None when the line is not a comment.

    Needed because a note is written *inside* a comment: reading `copy note: …` out of `{# … #}` without
    the delimiters would keep the closing brace in the sentence, and a note whose last character is `#}`
    is a note that says something odd about braces.
    """
    stripped = line.strip()
    for opener, closer in _COMMENT_PAIRS:
        if not stripped.startswith(opener):
            continue
        if closer and not stripped.endswith(closer):
            continue
        body = stripped[len(opener): len(stripped) - len(closer) if closer else len(stripped)]
        return body.strip()
    return None


def note_in(comment: str) -> str | None:
    """The explanation one comment line carries, or None if that line is not a note."""
    body = comment_body(comment)
    if body is None:
        return None
    found = _NOTE_RE.match(body)
    return found.group(1).strip() if found else None


def note_block(lines: list[str], line: int, lookback: int = 8) -> list[int]:
    """0-based indices of the note lines explaining the string at 1-based ``line``, in file order.

    The same positional discipline as :func:`marker_line`, because the same mistake is possible: a note
    filed above entry A belongs to entry A, and reading past a line of text or code would hand it to
    whatever neighbour sits below it. A claim line may sit *inside* the run — a note is written above the
    claim, so the order in the file is note, claim, string — and blank lines are skipped rather than
    treated as an edge. A plain comment stops the search: an explanation of why a constant exists is
    somebody else's prose, and folding it into the note would make it part of the reviewed unit and put a
    rewrite of it on the table.
    """
    found: list[int] = []
    for index in range(line - 2, max(line - 2 - lookback, -1), -1):
        raw = lines[index]
        text = note_in(raw)
        if text is not None:
            found.append(index)
            continue
        if _MARKER_RE.search(raw) is not None or not raw.strip():
            continue
        break  # a line of text, or a comment that belongs to something else
    return found[::-1]


def note_above(lines: list[str], line: int) -> str:
    """The explanation filed beside the string at 1-based ``line``, as its author wrote it ("" if none).

    Multi-line notes come back with their line breaks, because the breaks are how the note was written to
    be read; the fingerprint collapses them, so re-wrapping a note is not a change of claim.
    """
    return "\n".join(note_in(lines[index]) for index in note_block(lines, line))


def replace_marker(comment: str, marker: Marker) -> str:
    """``comment`` with the marker it carries swapped for ``marker``, keeping the rest of the line.

    A marker often shares its line with a real comment — `# #333: the model-thrash axis` above an entry —
    and replacing the whole line would delete somebody's explanation of why the entry exists. Only the
    claim is rewritten.
    """
    found = _MARKER_RE.search(comment)
    if found is None:
        return comment
    return comment[: found.start()] + str(marker) + comment[found.end():]


def classify(text: str, marker: Marker | None, markup: bool = False, note: str = "") -> str:
    """One of :data:`STATES` for this string, given the marker and the note beside it.

    ``markup`` says nothing is left to read once the protected spans are lifted — a `title="{{ X }}"`.
    No verdict is about that string, because there is no prose for any verdict to be about, and it is not
    a candidate either.
    """
    if markup:
        return "markup"
    if marker is None:
        return "todo"
    return marker.verdict if marker.fingerprint == unit_fingerprint(text, note) else "drift"


def reviewed(text: str, marker: Marker | None, note: str = "") -> bool:
    """Whether this exact text is what the marker beside it reviewed.

    The predicate behind #458's refusal to re-rewrite reviewed prose: it is true only for the text the
    marker is about, so a string edited since then is not "already reviewed" and a marker belonging to a
    neighbour never counts. The note is part of the comparison for the same reason #460 puts it in the
    fingerprint: text nobody has re-read since *their* note was filed is still reviewed, and a note that
    has been rewritten since is a claim about a different string.
    """
    return marker is not None and marker.fingerprint == unit_fingerprint(text, note)


def render_marker(marker: Marker, suffix: str) -> str:
    """The marker as one comment line, in the syntax the file already uses."""
    form = _COMMENT_FORMS.get(suffix)
    if form is None:
        raise ValueError(f"no comment syntax known for a file ending {suffix or '(no extension)'}")
    return form.format(payload=marker)


def insert_marker(source: str, line: int, marker: Marker, suffix: str) -> str:
    """``source`` carrying the marker for the string at 1-based ``line``: one claim, updated in place.

    Directly above is the only position :func:`marker_above` reads back, and copying the reviewed line's
    indent is what keeps the marker inside the dict entry, tag or paragraph the string sits in. Writing
    it *after* the string would land inside a multi-line value or after a sentence a reader is still
    finishing.

    When a marker already sits there — a `drift` string being reviewed again, or a `--force` pass — the
    existing claim is updated instead of a second one being stacked above it. A corpus that accumulates one
    comment per rewrite is a corpus where nobody can tell which claim is current.
    """
    lines = source.splitlines(keepends=True)
    if not 1 <= line <= len(lines):
        raise ValueError(f"no line {line} to mark")
    existing = marker_line(lines, line)
    if existing is not None:
        lines[existing] = replace_marker(lines[existing], marker)
        return "".join(lines)
    target = lines[line - 1]
    indent = target[: len(target) - len(target.lstrip())]
    comment = f"{indent}{render_marker(marker, suffix)}\n"
    return "".join(lines[:line - 1]) + comment + "".join(lines[line - 1:])


def render_note(text: str, suffix: str) -> list[str]:
    """``text`` as the comment lines a note is written in, one line of comment per line of note.

    Every line carries `copy note:`. Sharing the prefix is what makes a multi-line note unambiguous to read
    back: a run of `copy note` lines is one note, and any other comment sitting in the middle of the file
    is not part of it. The alternative — continuation lines with no marker of their own — would make a note
    and its neighbour's comment one block, which is how documentation comments start lying.
    """
    closer = _COMMENT_CLOSERS.get(suffix)
    if closer is None:
        raise ValueError(f"no comment syntax known for a file ending {suffix or '(no extension)'}")
    rendered: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if closer and closer in line:
            raise ValueError(f"a note in a {suffix} file cannot contain {closer!r}: it would close its "
                             f"own comment and the rest of the note would be lost")
        rendered.append(f"{_COMMENT_FORMS[suffix].format(payload=f'{_NOTE_PREFIX}: {line}')}")
    if not rendered:
        raise ValueError("a note is a sentence about what the string is for, and this text has none")
    return rendered


def insert_note(source: str, line: int, note: str, suffix: str) -> str:
    """``source`` with the note for the string at 1-based ``line``: one note, updated in place.

    The note goes above the claim, so the file reads explanation, verdict, string: what this copy is for,
    who checked it and when, then the copy. That ordering is also what keeps :func:`marker_line` cheap —
    the claim stays the line nearest the string it reviews.

    An existing note is replaced rather than added to. #460's note is meant to be *maintained*, and a file
    where four generations of an explanation pile up on one tooltip teaches a reader nothing about which
    one is true now. Pass an empty ``note`` to remove the block.
    """
    lines = source.splitlines(keepends=True)
    if not 1 <= line <= len(lines):
        raise ValueError(f"no line {line} to annotate")
    block = note_block(lines, line)
    indent = ""
    if block:
        first = lines[block[0]]
        indent = first[: len(first) - len(first.lstrip())]
        replaced = render_note(note, suffix) if note.strip() else []
        lines[block[0]: block[-1] + 1] = [f"{indent}{one}\n" for one in replaced]
        return "".join(lines)
    rendered = render_note(note, suffix) if note.strip() else []
    anchor = marker_line(lines, line)
    anchor = line - 1 if anchor is None else anchor
    target = lines[line - 1]
    indent = target[: len(target) - len(target.lstrip())]
    return "".join(lines[:anchor]) + "".join(f"{indent}{one}\n" for one in rendered) + "".join(lines[anchor:])


def state_counts(rows) -> dict[str, int]:
    """``{state: count}`` over scan rows, in :data:`STATES` order — the progress metric (#458)."""
    counts = dict.fromkeys(STATES, 0)
    for row in rows:
        counts[row.state] = counts.get(row.state, 0) + 1
    return {state: count for state, count in counts.items() if count}
