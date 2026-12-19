"""Protected spans and the deterministic checks — the half of #109 a model must not be trusted with.

A UI string in a Jinja template is prose with markup and template expressions inside it
(``title="… {{ s.id }} …"``, ``<p class="muted">… <code>x</code> …</p>``), and a model asked to "make
this clearer" will re-punctuate a ``{{ … }}`` or drop a ``<code>`` without noticing. So every span that
is not prose is lifted out before the model sees the text, replaced by a ``[[Pn]]`` placeholder, and put
back afterwards.

What comes back is then checked without a model: every placeholder present exactly once, every
technical identifier of the original still there, no identifier that was not in the original, the word
limit respected, no markup characters added, and no CJK text (English is the source text and
translations are produced separately, #184/#185). A rewrite that fails any of these is not shown as a
candidate; the tool reports what failed so the next attempt can be told what was wrong.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

# The placeholder shape. Plain ASCII on purpose: a exotic bracket is exactly the kind of character a
# model "tidies" away, and the check has to be able to count occurrences reliably.
PLACEHOLDER = "[[P{index}]]"
_PLACEHOLDER_RE = re.compile(r"\[\[P(\d+)\]\]")
# Every token shaped like a placeholder, including the ones that are not. A model told to "leave the
# [[Pn]] markers where they are" sometimes leaves that literal `n` in the prose (#905), and only
# `[[P0]]`-shaped tokens are real markers, so the invented-marker check below cannot see the echo —
# and `[` and `]` are deliberately not markup characters. Compared as a multiset against the source,
# so text that quotes a marker on purpose (this package's own docstrings and README) stays clean.
_ANY_PLACEHOLDER_RE = re.compile(r"\[\[[A-Za-z0-9_]*\]\]")

# Spans that are not prose and must survive byte-for-byte. Ordered; matching is non-greedy so a node
# with several inline code spans protects each of them separately.
_SPAN_PATTERNS: tuple[str, ...] = (
    r"\{#.*?#\}",  # Jinja comment
    r"\{%.*?%\}",  # Jinja statement (an {% if %} inside an intro paragraph is structure)
    r"\{\{.*?\}\}",  # Jinja expression (the value the page fills in)
    r"<code[^>]*>.*?</code>",
    r"<em[^>]*>.*?</em>",
    r"<strong[^>]*>.*?</strong>",
    r"<a[^>]*>.*?</a>",
    r"&[a-z]+;|&#\d+;",  # HTML entities: &lt;model&gt; is part of the sentence, not markup to clean
    # Any other tag, opening (with its attributes) or closing. Listed last so the specific patterns above
    # keep matching their whole element, and so a block of markup handed to the tool as one piece — a
    # table row, a group of cells — arrives as prose with its tags held aside rather than as text the
    # markup check would refuse.
    r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?>",
)
_SPAN_RE = re.compile("|".join(_SPAN_PATTERNS), re.DOTALL)

# Technical names the rewrite may not rename, add or drop. Deliberately narrow: a name-shaped token,
# not ordinary words. Ticket numbers, paths, env vars, snake_case setting keys, dotted module paths,
# CamelCase classes, and numbers (reported apart, because "2-4 decimals" becoming "four decimals" is a
# real violation but needs different wording in the report than a renamed key does).
_TICKET_RE = re.compile(r"#\d+")
# A path only counts when it starts a token: `and/or` is prose, `/v1/models` is a route.
_PATH_RE = re.compile(r"(?<![\w])/[A-Za-z0-9_.{}/-]+")
# A repo-relative file path (`docs/deployment.md`, `proxy/router.py`). The extension is required, so
# an ordinary slash in prose is not mistaken for a path, and the dotted pattern alone would only
# have caught the last segment.
_REL_FILE_RE = re.compile(r"(?<![\w./])[A-Za-z0-9_]+(?:/[A-Za-z0-9_.-]+)*/[A-Za-z0-9_.-]+\.[A-Za-z]{1,5}\b")
_ENV_RE = re.compile(r"\bBUNCHA_AI_[A-Z][A-Z0-9_]*\b")
_SNAKE_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b")
_DOTTED_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*\b)+")
_CAMEL_RE = re.compile(r"\b[A-Z][a-z]+(?:[A-Z][A-Za-z0-9]*)+\b")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
# Latin abbreviations read as dotted module paths to the regex above; they are prose, and replacing
# `e.g.` with `for example` is exactly the kind of clarity the tool is for. The general case is handled by
# :func:`_is_abbreviation` rather than by growing this list, because arbitrary text is full of them.
_ABBREVIATIONS = frozenset({"e.g", "i.e", "e.g.", "i.e."})

# Characters a rewritten prose node must never introduce: they would break a title="…" attribute or
# add markup to a text node. Apostrophes are allowed (valid in an attribute, and prose needs them).
# Exported because the CLI needs to know what "this text carries markup" means when it picks a guard.
MARKUP_CHARS: tuple[str, ...] = ('<', ">", '"', "{", "}", "`")
_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


@dataclass(frozen=True)
class Guarded:
    """A node's text with its non-prose spans replaced by placeholders.

    ``prose`` is what the model sees; ``spans`` is the protected text, indexed by placeholder number.
    Restoring is exact: ``restore(rewrite)`` puts each span back where the rewrite put its placeholder.
    """

    prose: str
    spans: tuple[str, ...]

    def restore(self, rewrite: str) -> str:
        """Put every protected span back. Raises if the rewrite lost, duplicated or invented one."""

        seen: list[int] = []

        def _sub(match: re.Match[str]) -> str:
            index = int(match.group(1))
            seen.append(index)
            if index >= len(self.spans):
                raise ValueError(f"rewrite invented a placeholder: [[P{index}]]")
            return self.spans[index]

        restored = _PLACEHOLDER_RE.sub(_sub, rewrite)
        expected = list(range(len(self.spans)))
        if sorted(seen) != expected:
            missing = [i for i in expected if i not in seen]
            duplicates = [i for i in set(seen) if seen.count(i) > 1]
            detail = ", ".join(
                [f"missing [[P{i}]]" for i in missing] + [f"duplicated [[P{i}]]" for i in duplicates]
            )
            raise ValueError(detail or "no placeholders restored")
        return restored


def guard(text: str) -> Guarded:
    """Lift every non-prose span out of ``text``, leaving ``[[Pn]]`` markers behind."""
    if _PLACEHOLDER_RE.search(text):
        raise ValueError("text already contains a [[Pn]] placeholder")
    spans: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return PLACEHOLDER.format(index=len(spans) - 1)

    return Guarded(prose=_SPAN_RE.sub(_sub, text), spans=tuple(spans))


def contains_cjk(text: str) -> bool:
    """English is the source text; a translation is produced from it, never in place of it (#184/#185)."""
    return bool(_CJK_RE.search(text))


def _is_abbreviation(token: str) -> bool:
    """True for a dotted initialism — `U.S.`, `U.K.`, `a.m.` — which is prose, not a name.

    The dotted-module pattern in :data:`_DOTTED_RE` reads `U.S.` as a module path, so a rewrite that spells
    it out ("United States") was refused for dropping an identifier that was never a name. Requiring every
    part to be one or two letters keeps that from letting a real name through: `admin.web`,
    `settings_catalog.py` and `queue_wait_timeout_s` all have a longer part.
    """
    if "/" in token:
        return False
    parts = [part for part in token.split(".") if part]
    return len(parts) >= 2 and all(part.isalpha() and len(part) <= 2 for part in parts)


def identifiers(text: str) -> set[str]:
    """Every name-shaped token in ``text`` — the things a rewrite may not rename or invent."""
    found: set[str] = set()
    for pattern in (_TICKET_RE, _PATH_RE, _REL_FILE_RE, _ENV_RE, _SNAKE_RE, _DOTTED_RE, _CAMEL_RE):
        found.update(token for token in pattern.findall(text) if not _is_abbreviation(token))
    return found - _ABBREVIATIONS


def numbers(text: str) -> set[str]:
    """Numeric tokens, reported separately from names (#109: keep numbers exactly)."""
    return set(_NUMBER_RE.findall(text))


def word_count(text: str) -> int:
    """Words in the prose, with protected spans counted as one token each.

    Text that already carries a `[[Pn]]` marker cannot be guarded — that placeholder scheme belongs to the
    guard itself — but a caller asking *how long is this* still deserves an answer. `scan` meets this
    reading docs prose about the marker, and a report command crashing on the thing it is describing is
    worse than a count off by the few tokens of a placeholder.
    """
    try:
        prose = guard(text).prose
    except ValueError:
        prose = text
    return len(prose.split())


def added_placeholders(before: str, after: str) -> list[str]:
    """Placeholder-shaped tokens ``after`` carries that ``before`` did not."""

    extras = Counter(_ANY_PLACEHOLDER_RE.findall(after)) - Counter(_ANY_PLACEHOLDER_RE.findall(before))
    return sorted(extras)


def check(
    original: str,
    rewrite: str,
    *,
    max_words: int | None = None,
    allow_markup: bool = False,
) -> list[str]:
    """Deterministic verdict on a rewrite: an empty list means every check passed.

    The restore happens here too, so a caller that only wants the failures does not have to know how
    the placeholders work.

    ``allow_markup`` is for text with no markup contract to keep — arbitrary prose rather than a string
    that will be pasted into a template attribute. A UI node may not gain a ``"`` or a ``<``; a paragraph
    of notes may gain a quotation, and refusing it there is only a false alarm. The rule is also
    original-aware in the strict mode: a source that already compares ``x < y`` may keep doing so.
    """
    failures: list[str] = []
    guarded = guard(original)

    try:
        restored = guarded.restore(rewrite)
    except ValueError as exc:
        return [f"protected spans: {exc}"]

    echoed = added_placeholders(guarded.prose, rewrite)
    if echoed:
        failures.append(f"placeholders added: {', '.join(echoed)}")

    lost = identifiers(original) - identifiers(restored)
    invented = identifiers(restored) - identifiers(original)
    if lost:
        failures.append(f"identifiers dropped: {', '.join(sorted(lost))}")
    if invented:
        failures.append(f"identifiers added: {', '.join(sorted(invented))}")

    lost_numbers = numbers(original) - numbers(restored)
    if lost_numbers:
        failures.append(f"numbers dropped: {', '.join(sorted(lost_numbers))}")

    if max_words is not None and word_count(restored) > max_words:
        failures.append(f"too long: {word_count(restored)} words, limit {max_words}")

    already = set(guarded.prose)
    added_markup = [char for char in MARKUP_CHARS if char in rewrite and char not in already]
    if added_markup and not allow_markup:
        failures.append(f"markup characters added: {' '.join(added_markup)}")

    if contains_cjk(restored):
        failures.append("non-English text: rewrite English first, then translate it separately")

    return failures


def check_plain(
    original: str,
    candidate: str,
    *,
    max_words: int | None = None,
    allow_markup: bool = False,
) -> list[str]:
    """Same verdict on a candidate that is complete text, with markup already in place.

    :func:`check` is for a model's answer, which carries ``[[Pn]]`` markers where the markup was lifted
    out. A text written or edited by hand has the markup in it, so there is nothing to restore: the two
    texts are compared as they stand. The protected spans are compared as a multiset rather than in
    order, because moving ``<strong>cold</strong>`` into a shorter sentence is a legitimate edit while
    losing a ``{{ … }}`` never is.

    ``allow_markup`` means the same as in :func:`check`: no markup contract to keep.
    """
    failures: list[str] = []
    before, after = guard(original), guard(candidate)

    echoed = added_placeholders(original, candidate)
    if echoed:
        failures.append(f"placeholders added: {', '.join(echoed)}")

    lost = Counter(before.spans) - Counter(after.spans)
    invented = Counter(after.spans) - Counter(before.spans)
    if lost:
        failures.append(f"protected spans dropped: {', '.join(sorted(lost))}")
    if invented:
        failures.append(f"protected spans added: {', '.join(sorted(invented))}")

    missing_names = identifiers(original) - identifiers(candidate)
    extra_names = identifiers(candidate) - identifiers(original)
    if missing_names:
        failures.append(f"identifiers dropped: {', '.join(sorted(missing_names))}")
    if extra_names:
        failures.append(f"identifiers added: {', '.join(sorted(extra_names))}")

    lost_numbers = numbers(original) - numbers(candidate)
    if lost_numbers:
        failures.append(f"numbers dropped: {', '.join(sorted(lost_numbers))}")

    if max_words is not None and word_count(candidate) > max_words:
        failures.append(f"too long: {word_count(candidate)} words, limit {max_words}")

    added_markup = [char for char in MARKUP_CHARS if char in after.prose and char not in before.prose]
    if added_markup and not allow_markup:
        failures.append(f"markup characters added outside a protected span: {' '.join(added_markup)}")

    if contains_cjk(candidate):
        failures.append("non-English text: rewrite English first, then translate it separately")

    return failures
