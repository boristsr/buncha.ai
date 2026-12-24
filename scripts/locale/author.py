"""The catalog author (#498): a Gemma translates the corpus, and code checks every answer.

This replaces the word-substitution generator that wrote `locale/pir/messages.po` — `you`→`ye`,
`cost`→`plunder`, and ~430 message ids hand-named into decoration groups so a substitution could not
rename a column header. That was a glosser, not a translator: every rule was English→Pirate, so it
could not serve a real language, and every wrapped page added bookkeeping to a list nobody enjoys
maintaining. The maintainer's replacement brief was *"make it use the same LLM as the document rewriter
with Gemma and have it rewrite all the English stuff for pirate in pirate style"*, with the condition
that decided the design:

> I expect that all future translations will also use an LLM workflow, so this will also test the same
> workflow.

So there is **one** author and it is locale-agnostic. Everything specific to Pirate — its voice, the
terms that are not prose, its examples, its catalog header — is a `Brief` in `briefs.py`. A second
language is a second brief, or no brief at all: a person's catalog is filled by a person, and this code
stays out of it.

Three guarantees, each the same one the deterministic generator was built to give, re-formed for a model:

* **A person's finished entry is never overwritten.** #565 made this provenance-aware: the tool stamps
  `# authored-by: scripts/locale/author.py` on every entry it writes, and the marker — not the `fuzzy`
  flag — is what decides who may re-author an entry. The tool's own entry is asked again when today's
  checks refuse it or `--reauthor` says flavour pass; a person's entry is flagged `fuzzy` when a rule
  change makes its answer stale, and its text is left for them to fix.
* **Nothing ships that a model should not have been trusted with.** Each answer is checked *without a
  model*: every tag and entity back byte-identical and in the same order, every `%(name)s` back with
  its name — free to sit where the target language reads best (#560's ruling), every number kept, no
  markup invented, the technical terms this locale must not translate still present, a label not grown
  into a paragraph. A failure is fed back and retried; a failure that survives the retries leaves the
  entry as it was and is reported. A re-worded interpolation is a broken page, and an entry that
  renders English is a locale switch that does not work.
* **Nothing renders the English unchanged.** #388 made that the acceptance test for the whole locale,
  and it is the rule that survives here while the decoration rule around it did not: the maintainer's
  review of the first model output was *"No vessels in the fleet is fine. Yer Keys would be fine"*,
  which frees the model to rename what a label names and to choose its own flavour. What it may not do
  is say nothing.

The model is `scripts/docwriter/gemma.py`'s — the same endpoint, the same key resolution, the same
`--model auto` list-matching as the copy pass — and the span discipline is `scripts/docwriter/spans.py`'s:
non-prose is lifted into `[[Pn]]` before the model sees a string and put back after, so a model cannot
re-punctuate an interpolation. Batched, because 1,124 entries at one call each is a slow afternoon and
five strings answer in under a second once the model is warm. Cached, because a run of that length
*will* be interrupted, and an interrupted run that restarts from nothing is a run nobody finishes. Read
by a second model when `--verify-model` names one (#647), which is the only part of this that asks a
model what it thinks of another model's work rather than checking the work itself.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from babel.messages.catalog import Catalog, Message
from babel.messages.pofile import read_po, write_po

from buncha_ai import i18n
from scripts.docwriter import gemma
from scripts.docwriter.spans import MARKUP_CHARS, PLACEHOLDER, Guarded

from . import briefs, page_gaps, terminology
from . import extract as extract_mod

# #794: `sync` and `author` are two writers of the same bytes, so they have to agree on the header.
# #789 made `POT-Creation-Date` a constant for exactly one reason — a field two branches cannot agree
# on is a conflict with no content in it — and an `author` run undid it, because the catalog it holds
# was just updated from a freshly extracted template and Babel copies that template's clock.
from .sync import CATALOG_CREATION_DATE, forms_of, shortened

REPO = Path(__file__).resolve().parents[2]
# The translation cache. `.cache` is git-ignored, which is the right home for build state that is not a
# secret: `/tmp` is wiped by a reboot and takes the run's work with it, and beside the code it would
# dirty `git status` for the next `git add -A`. It is keyed on (model, brief, English source), so a
# stale hit cannot masquerade as a fresh translation — see `Brief.fingerprint`.
CACHE_DIR = REPO / ".cache" / "locale-author"
# The wholesale gate on a cache file: bump it when a check gets **stricter** and every entry starts over.
# It is the coarse half of the answer — `load_cache` also re-runs the current checks on each stored
# answer, which is what makes it safe to leave this number alone when a check only widens what it
# accepts. What it guards against either way is the same: a catalog reporting 100 % under checks it was
# never put through.
#
# #498's flourish rule is a stricter check that did **not** bump it, and the reason is the re-check: a
# stored answer that the new rule refuses fails `_still_accepted` on load and is asked again, which drops
# the ~120 echoed entries and keeps the ~995 answers already reviewed and shipped. Bumping would have
# thrown away approved copy to achieve the same result. Bump this number for a change the pair alone
# cannot see — a different prompt, a different model, a rule that depends on more than one string.
# #533's sprinkled-English rule is another stricter check that did not bump it for the same reason: it
# reads only `source` and `translated`, and answers written in a Latin script cannot trigger it, so the
# shipped Pirate catalog is untouched by it either way.
RULES_VERSION = "498.4"

# #565's provenance record: the comment this tool stamps on every entry it writes, and the only gate on
# who may re-author one. It lives in `user_comments`, not `auto_comments`, because `Catalog.update` — the
# merge every run starts from — preserves `user_comments` and drops `auto_comments` on entries it already
# holds, and a mark that did not survive the merge would be no mark at all. Absence is the other half of
# the rule: an entry without this comment is a person's, and the tool flags it but never replaces it.
AUTHOR_MARKER = "authored-by: scripts/locale/author.py"

DEFAULT_BATCH = 16
# A batch's worth of source characters. The corpus's longest id is 1,381 characters, and sixteen of
# those is a call that runs for two minutes or runs out of room; the budget gives an oversized tooltip
# its own call without slowing the hundred two-word labels around it.
BATCH_CHARS = 2200
# Rounds of ask → check → feed the reason back. Two is usually enough; a third catches a model that
# answered the previous ask's numbering.
ATTEMPTS = 3

# What each ask of one batch is sampled at, in order. A retry that repeats the first question at the same
# temperature is the same question, and the entries that refuse all three asks are nearly always one
# failure the model keeps repeating into itself — it copies the line it was given, is told the copy is a
# copy, and copies it again. Wording the answer hotter is the only other thing the second ask carries
# besides the feedback line, and it is what breaks that loop on the handful of long sentences where it
# happens.
TEMPERATURES = (0.85, 1.05, 1.25)

# What the reviewer is sampled at, below the author's coolest. The author is being asked to invent a
# sentence in a voice; the reviewer is being asked to compare two sentences it can see, and a high
# temperature turns a comparison into another performance — including, measured on the first runs that
# had one, a reviewer that starts writing its own favourite translation instead of a verdict.
REVIEW_TEMPERATURE = 0.2

# What is not prose in a UI message id, and must come back byte-for-byte. Ordered, first match wins:
#
# * `<code>…</code>` as a **whole element**, because inside it is a literal the router accepts
#   (`fastest`, `queue_wait_timeout_s`) and translating it tells a reader to submit something the form
#   will refuse. `<em>` and `<strong>` are the opposite — their contents *are* the copy — so those keep
#   only their tags protected, and the words between them stay the model's to flavour.
# * entities, which are part of the sentence: `&#8220;` is the quote a tooltip is quoting, not markup
#   to tidy away.
# * gettext interpolation, numeric specs included, and the doubled `%` a literal percent is written as
#   — `saves %(pct)s%%` is one id in which neither mark may be *lost*; where each may *sit* is #560's
#   split below (the interpolation is order-free, the `%%` is not).
# * every other tag with its attributes, which is what keeps `<a href="…">` and its `</a>` around the
#   words the model reorders.
# A named interpolation, spelled once so the lift and the kind-split cannot drift apart. #560's ruling
# (comment 23240) splits the span contract by what a span *is*, and this is the shape that separates
# the two kinds: the name travels with its value, so these are order-free, while tags, entities and
# `<code>` elements carry meaning by where they sit and keep the English order. A `<code>` element or
# a tag that *contains* a `%(...)` — an `href`, say — is not one: the whole span is what comes back,
# and `fullmatch` says so.
_NAMED_INTERP = r"%\([A-Za-z_][A-Za-z0-9_]*\)[-+ #0]*\d*(?:\.\d+)?[sdifo]"
_PROTECTED = re.compile(
    r"<code[^>]*>.*?</code>"
    r"|&[a-zA-Z]+;|&#\d+;"
    r"|" + _NAMED_INTERP +
    r"|%%"
    r"|</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?>"
)
_NAMED_SPAN = re.compile(_NAMED_INTERP)
_PLACEHOLDER_RE = re.compile(r"\[\[P(\d+)\]\]")

# A line of the model's answer: `1. text`, `1) text`, `1: text`, `[1] text`, optionally bulleted. The
# number is only accepted when it is the next one expected, which is what keeps a translation that
# legitimately *begins* with a number — `24 hours, arrr` — from being read as line 24. A line with no
# number is a continuation of the one above it: models wrap a long tooltip, and they did not mean to
# insert a line break.
_ANSWER_LINE = re.compile(r"^\s*(?:[-*]\s*)?\[?(\d+)\]?[).:\s]\s*(.*)$")


class AuthorError(RuntimeError):
    """The run cannot go on: no brief, no endpoint, or an answer that cannot be lined up."""


@dataclass(frozen=True)
class Unit:
    """One catalog entry to author. A plural entry is one unit carrying both English forms."""

    msgid: str | tuple[str, str]
    forms: tuple[str, ...]

    @property
    def key(self) -> str:
        return str(self.forms[0])


@dataclass(frozen=True)
class Line:
    """One string to translate. A plural entry contributes two, always asked and answered together."""

    unit: str
    form: int
    forms: int
    raw: str
    guarded: Guarded

    @property
    def source(self) -> str:
        """The English with its non-prose spans lifted: what the model is shown."""
        return self.guarded.prose


@dataclass(frozen=True)
class Verdict:
    """The deterministic check's answer about one translation, markers still in place.

    ``hard`` is what makes the *page* wrong: a lost interpolation, an invented tag, a dropped number.
    ``soft`` is what makes the *locale* wrong: an entry that renders English, a column header grown
    into a sentence. Both are retried with the reason, and both block the entry if the reason survives
    — the split is for the report, not a licence to ship the soft half.
    """

    hard: tuple[str, ...] = ()
    soft: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.hard and not self.soft

    @property
    def reasons(self) -> tuple[str, ...]:
        return (*self.hard, *self.soft)


def protect(text: str) -> Guarded:
    """Lift every non-prose span out of ``text``, leaving ``[[Pn]]`` markers behind."""
    if _PLACEHOLDER_RE.search(text):
        raise AuthorError(f"a message id cannot carry a [[Pn]] marker of its own: {text!r}")
    spans: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return PLACEHOLDER.format(index=len(spans) - 1)

    return Guarded(prose=_PROTECTED.sub(_sub, text), spans=tuple(spans))


def validate(line: Line, answer: str, brief: briefs.Brief) -> Verdict:
    """The check on one model answer, in the shape it comes back: markers still in place.

    The restore is part of the check, so a caller cannot get a passing verdict for text it is not
    allowed to put in the catalog. Everything past the restore is :func:`check_pair`, which is also what
    judges the committed catalog.
    """
    try:
        restored = line.guarded.restore(_drop_legend(answer, line))
    except ValueError as exc:
        # The wording matters because it goes back to the model as feedback: `missing [[P0]]` on its
        # own reads like a formatting complaint, and the mistake it names is usually that the model
        # wrote the literal text the marker stands for.
        shape = ""
        if "duplicated" in str(exc):
            # What this actually looks like in practice, on a short fragment out of context: the model
            # answering `engine: [[P0]] [[P0]] engine, arrr` — two candidate wordings, because it was
            # not sure which one it liked. Naming that is worth a sentence; "put every marker back"
            # does not tell it the second one was the problem.
            shape = (
                " A line that uses a marker twice reads as two answers written on one line: choose "
                "one wording and give only that."
            )
        return Verdict(hard=(
            f"the markers were not carried back: {exc}. Put every `[[Pn]]` the line was given into "
            f"your answer for that line — not the text it stands for, and never one it did not have"
            f"{shape}",
        ))
    return check_pair(line.raw, restored, brief, msgid=line.unit)


def _without_spans(source: str, text: str) -> str:
    """``text`` with every protected span of ``source`` taken out of it.

    The shape the markup-character comparison needs: it asks what the translator *authored*, so only the
    spans the English licensed may be excused. Lifting whatever spans ``text`` happens to hold would
    excuse an invented `<b>` — the exact thing the check exists to catch.
    """
    out = text
    for span in dict.fromkeys(_PROTECTED.findall(source)):
        out = out.replace(span, "")
    return out


# A word, kept whole: apostrophes and the slash inside a unit belong to the word (`tok/s`, `Waitin'`).
# Digits count, because `p95` and `24` are what a header says the column holds.
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/’']*", re.UNICODE)

# What joins a flourish to the line, and so belongs to neither half when the line is split.
_JOINERS = " ,;:—–…"


def _words(text: str) -> list[str]:
    """The words of ``text``, casefolded — the only part of a line the translator may choose."""
    return [one.casefold() for one in _WORD_RE.findall(text)]


# One character standing for a protected span while the flourish rule reads a line. It is not a word to
# `_WORD_RE`, so it neither anchors the tail walk nor counts as wording.
_SPAN_MARK = "\x00"


def _prose_only(text: str) -> str:
    """A line with every protected span replaced by a single mark that is not a word.

    The flourish test compares wording, and a placeholder or a tag is not wording: `Revoke %(name)s,
    arrr` is the English with a tail on it, and a raw string comparison would have to notice that the tail
    sits *between* the placeholder and the end of the line. Lifting the spans on both sides with the same
    mark leaves only the words the translator chose; whether those spans survived intact is the job of the
    marker checks beside this one.
    """
    return " ".join(_PROTECTED.sub(_SPAN_MARK, text).split())


def _bare(text: str) -> str:
    """``text`` without the punctuation that decorates its end.

    Comparison for the flourish rule is made on wording, and an answer is allowed to move a line's closing
    bracket or full stop around when it bolts something on — `(%(scope)s · %(count)s granted, arrr)` keeps
    its `)`, one token after the flourish, so a head built from the tokens before the flourish cannot match
    the source byte for byte. Both sides give their trailing punctuation up, so only the words are compared;
    a line that changed *nothing but* its terminal punctuation is still the English, which is the thing this
    rule is about.

    Sentence punctuation has to come off as well as brackets and joiners. The first version of this stripped
    `)]}` and the commas and dashes that attach a tail, and left `.` and `?` on, which let every entry whose
    English ends in a full stop walk straight past the rule: `Latest 100 requests.` answered as `Latest 100
    requests, arrr.` has a head of `Latest 100 requests,` and a source of `Latest 100 requests.`, and neither
    matched the other. The tail was visible, the comparison was not, and 45 entries in the shipped catalog
    were English plus a flourish that the check in this file had been written to refuse.
    """
    return text.rstrip(f"{_JOINERS})]}}»\"'”’" + ".?!")


def _split_flourish(source: str, translated: str) -> tuple[str, str]:
    """``translated`` split into the part that is the English and the tail bolted onto it.

    This is the shape the flourish rule has to recognise, and it is recognised **structurally** rather
    than against a list of interjections. A vocabulary would be evadable in the obvious way: the author
    that produced `Avg decode (ms), scuttle` used a flavour word no list of interjections carried, and a
    list the model can step one word off is not a check. So the tail is whatever runs off the end of the
    answer made of words the English never said, and the head is everything up to the first of the
    English's own words going backwards. A prefix does real work — `Yer API key` is a re-wording — so only
    the tail is stripped, and a token carrying a word the English used stops the walk: `Total (ms) arrr`
    strips, `Yer total (ms) arrr` does not.

    A token with no words in it at all — a span mark, bare punctuation — is never decoration, so it stays
    with the head rather than being swallowed. Nothing here knows anything about pirates either, which is
    what keeps the rule usable by a language with no interjections: with nothing to recognise, only the
    identical-answer rule can fire.
    """
    said = set(_words(source))
    tokens = translated.split()
    cut = len(tokens)
    while cut:
        found = _words(tokens[cut - 1])
        if not found or any(one in said for one in found):
            break
        cut -= 1
    return " ".join(tokens[:cut]), " ".join(tokens[cut:]).strip(_JOINERS)


def _repeats_the_english(source: str, tail: str) -> bool:
    """Whether ``tail`` re-says wording the English already used, instead of only decorating it.

    This is what decides *which* reason an echo gets. A tail that carries the English's own words is a
    second wording of the line and the model has to throw one of them away; a tail made only of words the
    English never used is decoration, and the model has to re-word the line from the front. Apostrophes are
    given up on both sides, because `engine's` and `engine` are the same word said twice, and one-letter
    fragments (`a'`, `o'`) are too weak a signal to decide anything on.
    """
    said = {one.strip("’'") for one in _words(source)}
    return any(one.strip("’'") in said for one in _words(tail) if len(one) > 2)


def flourish_tail(source: str, translated: str) -> str:
    """The decoration this answer has bolted onto the English, or `""` when it is not doing that.

    #388 already refuses an answer *identical* to the English, and #498's author found the loophole that
    check cannot see: 182 of the catalog's 1,126 ids came back as the English plus a flourish (`Error
    rate, matey`), which satisfies "not the English" while translating nothing. The maintainer's ruling
    splits it by what the line *is* — an ordinary label has to be genuinely re-worded, while a header that
    is a measurement and its unit keeps its tail, because a header is what the column says it holds — and
    the exemption is the declared id list `Brief.unit_headers`, applied by the caller rather than here.
    """
    source_prose = _prose_only(source)
    head, tail = _split_flourish(source_prose, _prose_only(translated))
    if not tail or _bare(head).casefold() != _bare(source_prose).casefold():
        return ""
    # The comparison gives up the source's own trailing punctuation (see `_bare`); the *displayed* tail
    # should not show it, because `plus 'arrr)'` reads like the answer added a bracket.
    return tail.strip(f"{_JOINERS})]}}")


def english_head(source: str, translated: str) -> str:
    """The wording this answer piled on top of the English, when it *begins* with the English word for word.

    The tail walk in :func:`flourish_tail` finds an answer that is the English and then decoration. It
    cannot see the same failure in two other shapes, both of which #498's run actually produced:

    * the tail carries a word the English used — `Engine API key` answered as `Engine API key the engine's
      secret code`, where the walk stops on `engine's` and calls the rest of the line the head;
    * the English is repeated before anything else — `Pin` answered as `Pin The Pin`, where the very last
      token is an English word and there is no tail to strip at all.

    A line that starts with everything the English said, in order, and then goes on, has not translated
    anything either way round: whatever follows the English is decoration or an added claim. Matching on
    the word *sequence* rather than on a substring is what keeps the legitimate prefix alive — `Yer API key`
    and `The Pin` are re-wordings and do not begin with the English, while a keep term or a units header
    appearing once inside a real translation is not the whole line at the front of it.
    """
    source_words = _words(_prose_only(source))
    written = _words(_prose_only(translated))
    if len(written) <= len(source_words) or written[: len(source_words)] != source_words:
        return ""
    # The tail is cut at the *word* count rather than the token count, so a token holding two words —
    # `a-b`, `<code>x</code> y` once lifted — cannot shift where the split lands.
    seen = 0
    tokens = _prose_only(translated).split()
    for index, token in enumerate(tokens):
        seen += len(_words(token))
        if seen >= len(source_words):
            # The tail is shown to the model as feedback, and a span mark in it reads as a character the
            # answer added. What the tail *is* is the wording after the English.
            return " ".join(" ".join(tokens[index + 1 :]).replace(_SPAN_MARK, "").split())
    return ""


# The letters Unicode assigns to the Latin script: ASCII, Latin-1, and the Latin Extended blocks.
# Asking `ord(c) < 128` instead would call a French answer non-Latin on its first accented letter, and
# #533's decision 2 rules on the *script*, not on the ASCII range.
_LATIN_BLOCKS: tuple[tuple[int, int], ...] = (
    (0x0041, 0x005A),
    (0x0061, 0x007A),
    (0x00C0, 0x024F),
    (0x1E00, 0x1EFF),
    (0x2C60, 0x2C7F),
    (0xA720, 0xA7FF),
)


def in_other_script(text: str) -> bool:
    """Whether ``text`` is written in letters outside the Latin script.

    This is the discriminator #533's decision 2 chose, and it is derived from the answer rather than
    declared on a brief on purpose. `错误` and `yer` are both ordinary content words, so no vocabulary
    list can tell "the model appended one word to the English" from "the flavour locale clothed the
    English", which #498 rules Pirate may do. The scripts *can* be told apart, and a rule that keys on
    the script covers `zh-Hans` now and `zh-Hant`, Japanese, Korean, Cyrillic or Arabic later without a
    list anyone has to remember to extend — and cannot be loosened by editing a brief.
    """
    return any(
        one.isalpha() and not any(low <= ord(one) <= high for low, high in _LATIN_BLOCKS)
        for one in text
    )


def _keeps_pattern(terms: frozenset[str], flags: int = 0) -> re.Pattern[str] | None:
    """One alternation over the declared keep-terms, each matched **as a word**, longest first.

    The keep rule asks whether a line *uses* a term, and "uses" cannot mean "contains". #550's approved
    `ms` row made the substring reading bite on the guide's own copy: `Params` contains `ms`, so 参数 read
    as a unit that had been translated, and twenty of the forty corpus ids containing `ms` were ordinary
    words with the unit hiding inside them (`params`, `items`, `administrator`). A keep list that holds a
    short word would then ask every one of those lines to keep a unit it never said.

    Two details of the bound are deliberately not `\\b`:

    * The bounds are **letters**, so a Han character does not count as one. An answer in another script
      writes the unit glued to its own wording (`平均ms`), and `\\b` is a boundary against `\\w`, which
      counts 平 as a word character — so `\\bms\\b` would not see the unit in precisely the answer the
      ruling exists to allow.
    * The tail accepts the plural an English line writes on the term, so `cookie` matches `cookies`. The
      corpus spells both, and a keep term names the thing rather than one number of it; without this the
      plural would stop the rule firing at all, which is exactly where an answer could most easily
      translate it.

    ``flags`` exists for one caller: the *must-keep* direction above is held to the exact spelling the
    English wrote (`Tok/s` is not `tok/s`), while a word being **allowed** to stand at all is a statement
    about the word, not its case, so the strict rule passes :data:`re.IGNORECASE`.
    """
    if not terms:
        return None
    bounded = []
    for term in sorted(terms, key=len, reverse=True):
        head = r"(?<![A-Za-z])" if term[:1].isalpha() else ""
        tail = r"(?:e?s)?" if term[-1:].isalpha() else ""
        bounded.append(f"{head}(?:{re.escape(term)}{tail})(?![A-Za-z])")
    return re.compile("|".join(bounded), flags)


def _keeps_used(text: str, terms: frozenset[str], pattern: re.Pattern[str]) -> set[str]:
    """Which of ``terms`` ``text`` writes. Case-sensitive: each entry is held to the spelling it was given.

    The whole match, not ``findall``: an alternation with a group per branch makes ``findall`` return one
    tuple per match, so every term looks absent. Each hit is mapped back to the declared spelling when the
    only difference is the plural the English was free to write.
    """
    found: set[str] = set()
    for match in pattern.finditer(text):
        written = match.group()
        if written in terms:
            found.add(written)
            continue
        for cut in ("es", "s"):
            if written.endswith(cut) and written[: -len(cut)] in terms:
                found.add(written[: -len(cut)])
                break
    return found


def _keeps_sides(source: str, translated: str, terms: frozenset[str]) -> tuple[set[str], set[str]]:
    """The keep terms the English used, and the ones the answer wrote — one pattern, measured both ways."""
    pattern = _keeps_pattern(terms)
    if pattern is None:
        return set(), set()
    return _keeps_used(source, terms, pattern), _keeps_used(translated, terms, pattern)


def _unkept(text: str, terms: frozenset[str]) -> str:
    """``text`` with the brief's declared keep-terms removed, each on whole words only.

    A bare `str.replace` would also cut a term out of the middle of an ordinary word — a declared `ms`
    turning `items` into `ite` and leaving a fragment no answer contains. The bound is the same
    :func:`_keeps_pattern` the keep rule beside it uses, so the two rules cannot disagree about whether a
    line said the word.
    """
    pattern = _keeps_pattern(terms)
    if pattern is None:
        return text
    return pattern.sub(" ", text)


# A Latin word in an answer needs one of these to be allowed, and the list is the guide's own: *Kept Latin*,
# a *Kept shapes* rule, a *Ruled entries* row this line names the figure of, `name_ids`. Four of the nine
# *Kept shapes* are patterns on the text here. `code element` needs no pattern, because :func:`_prose_only`
# has already lifted those spans out of what this reads; `product wordmark` needs none either, because the
# wordmark is the template's own chrome — an answer holds copy, and the name an id carries is *Kept
# Latin*'s `buncha.ai`, not a shape; `language tag or language name` is measured from the
# picker's own data rather than from a pattern, since no pattern knows which hyphenated string is a tag; and
# two are deliberately **absent** — `value the router or the API prints`, because #533 decision 4a rules a
# status *word* translates (a card says 在线, not `online`), and `name the operator typed`, because an answer
# cannot know what somebody called a server and every one of them arrives through a placeholder anyway.
# `quoted literal` is on the list because copy holds a backquoted string as *characters*, not as markup:
# `<code>` is lifted by `_prose_only`, `` `queue_full` `` in a tooltip is not, and the guide rules both the
# same shape.
_STRICT_KEEP_SHAPES = ("quoted literal", "key, env name or code", "protocol or header name",
                       "figure or instant")

# A Latin word, delimited by letters rather than by `\w` for the same reason :func:`_keeps_pattern` is: an
# answer in another script writes `平均ms` and `\w` counts 平. A hyphen is **not** inside a word, so
# `OpenAI-compatible` gives `OpenAI` and `compatible` — the first licensed, the second refused, which is
# exactly the distinction. A dot and a slash are inside, because `llama.cpp` and `Tok/s` are one thing.
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[./][A-Za-z0-9]+)*")


# A word that is part of an **address** rather than a word: a scheme (`https://`), a door path
# (`/v1/messages`), a host with a port (`127.0.0.1:8000`). The guide rules these Latin in two places —
# *figure or instant* ("an address") and *key, env name or code* ("a door path") — and `page_gaps`' patterns
# cover the IPv4 form only, because on a rendered page the rest is nearly always inside `<code>`. Copy says
# otherwise: `Use https:// on the engine URL` and `a /v1/messages client` are Latin bytes a reader pastes, and
# asking a Chinese answer to translate them would ask it to mis-spell a URL. The leading slash is the whole
# distinction: `/v1/messages` is a path, while the slash inside `on/off` joins two words that translate.
_ADDRESS_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]*://|(?<![A-Za-z0-9/])/[A-Za-z0-9][A-Za-z0-9/._~:%-]*"
)


def _names(sequence: list[str], words: list[str]) -> bool:
    """Whether ``sequence`` appears in ``words`` as consecutive words, ignoring everything between them."""
    if not sequence or len(sequence) > len(words):
        return False
    span = len(sequence)
    return any(words[start : start + span] == sequence for start in range(len(words) - span + 1))


def _figure_latin(source: str, guide: terminology.Guide) -> set[str]:
    """The Latin this guide licenses **for one line**, because that line names the figure it rules.

    #550 settled the last open half of #533's decision 3: a tooltip explaining the `Completion Tokens`
    column keeps `Tokens`, because `Tokens` is the word the reader is looking at in the header above it.
    That ruling is already in the guide as data — `Completion tokens` → 输出 Tokens says, in the only
    notation the guide has, what this locale writes for that figure — so the licence is read from those
    rows rather than from a second list that would have to be kept in step with them.

    The licence is **per line**, and that is what keeps `token` out of *Kept Latin*: the guide rules 令牌 in
    a sentence and for a credential, so a line may not borrow the header's Latin unless it says the header's
    own words. `tokens per request` borrows nothing (令牌); `per million completion tokens` names the ruled
    figure and keeps it. The *keep* direction is a different rule and stays held to the exact spelling the
    English was given; a licensed word here only **may** stay.
    """
    words = _words(_prose_only(source))
    licensed: set[str] = set()
    for row in guide.entries:
        written = _LATIN_WORD_RE.findall(_prose_only(row.target))
        if not written:
            continue
        if _names(_words(_prose_only(row.msgid)), words):
            licensed.update(written)
    # Both numbers of the unit are licensed: the guide spells `Tokens`, and a Chinese line is free to write
    # the singular the English happened to use. The *must-keep* direction stays held to the given spelling;
    # this is only permission to stand.
    return licensed | {one[:-1] for one in licensed if one[-1:] == "s"}


def latin_not_declared(
    source: str, translated: str, guide: terminology.Guide, keeps: frozenset[str]
) -> tuple[str, ...]:
    """Every Latin word an answer wrote that nothing in this locale declares it may write.

    The residue of #533's decision 2. An answer that rewrote the line and left one English word standing
    (`每个请求的 token 数`) failed nothing: the two flourish rules walk ASCII words, so one foreign word is
    invisible to them, and :func:`english_left_standing` fires only when **every** English word survives.
    So a machine-authored catalog could re-import English one word at a time, and the only thing that would
    notice is a person reading the page.

    A word is allowed when a keep list holds it (any case: a keep list rules the *word*, while the must-keep
    direction above stays held to the spelling it was given), when it sits inside a phrase one of those lists
    holds, when a *Kept shapes* rule covers it where it sits, when it is part of an address or a door path,
    when it is a language tag or a language's own name, or when :func:`_figure_latin` licenses it for **this**
    line because the English names a figure the guide already answers in Latin.
    """
    licensed = {one.casefold() for one in keeps} | {
        one.casefold() for one in page_gaps.language_names()
    }
    prose = _prose_only(translated)
    covered = [(match.start(), match.end()) for name in _STRICT_KEEP_SHAPES
               for match in page_gaps.SHAPE_PATTERNS[name].finditer(prose)]
    covered += [(match.start(), match.end()) for match in _ADDRESS_RE.finditer(prose)]
    # Phrases and plurals are measured where they sit, exactly as the shape rules above are: a keep list and
    # the picker's own names both hold multi-word entries (`buncha.ai`, `LM Studio`, `zh-Hans`), and a word
    # extractor that splits on the space or the hyphen would ask a correct answer to translate half of a
    # product name, or half of a language tag a `?lang=` carries (#540). The units licensed for *this* line
    # join the same span list, case-insensitively: the guide spells `Tokens` and an answer is free to write
    # the singular.
    declared = keeps | page_gaps.language_names()
    for pattern in filter(None, (_keeps_pattern(declared),
                                _keeps_pattern(frozenset(_figure_latin(source, guide)), re.IGNORECASE))):
        covered += [(match.start(), match.end()) for match in pattern.finditer(prose)]
    stray: list[str] = []
    for match in _LATIN_WORD_RE.finditer(prose):
        word = match.group()
        if word.casefold() in licensed:
            continue
        if any(lo <= match.start() and match.end() <= hi for lo, hi in covered):
            continue
        if word.casefold() not in {one.casefold() for one in stray}:
            stray.append(word)
    return tuple(stray)


def english_left_standing(
    source: str, translated: str, brief: briefs.Brief, keeps: frozenset[str] | None = None
) -> tuple[str, ...]:
    """Every English word of ``source`` an answer in another script left standing, in the English's order.

    `()` when the answer rewrote the line — which is what makes this a rule about the failure rather
    than a demand to translate a term the locale legitimately keeps.

    #533's decision 2. `Error rate` answered as `错误 Error rate` passes every other check in this file:
    :func:`flourish_tail` and :func:`english_head` walk ASCII words, so a Chinese word is invisible to
    both and the answer's bare wording compares equal to the English's. For Pirate that shape was 85
    shipped entries and is the style — a flavour locale clothes the English rather than rewriting it —
    so scoping is what keeps #498's ruling intact while refusing the same shape in a language that is
    expected to say the line in its own words.

    Declared wording is not surviving English: protected spans (a placeholder, a `<code>` literal, an
    entity) and the declared keep-terms come out of both sides first, so an id made only of terms —
    `OpenAI /v1` — has nothing left to survive and passes. **Every** remaining word must still be
    present, in order: one English word inside a genuine translation is a term the brief should declare,
    not a reason to refuse the translation. An answer equal to the English is the identical rule's
    business, and `name_ids` is that rule's permission, so neither is reported twice.

    ``keeps`` is the list the *judge* resolved for this id — the guide's locale-wide words plus the
    brief's own, minus the id's overrides — so a word this entry is exempt from cannot make an answer look
    like English with decoration bolted on it. `token` is that case: ruled Latin in `Total tokens`, ruled
    令牌 in `Your tokens`.
    """
    if not in_other_script(translated) or len(translated) <= len(source):
        return ()
    kept = brief.keep_terms if keeps is None else keeps
    said = _words(_unkept(_prose_only(source), kept))
    if not said:
        return ()
    written = _words(_unkept(_prose_only(translated), kept))
    cursor = 0
    for one in said:
        try:
            cursor = written.index(one, cursor) + 1
        except ValueError:
            return ()
    return tuple(_WORD_RE.findall(_unkept(_prose_only(source), kept)))


_FIGURE_RE = re.compile(r"\d+(?:\.\d+)?")

# A CJK corner bracket sitting on a quotation mark, on either side of it, in either nesting order. Quotes
# are written both ways this code sees them: as the HTML entity the corpus and the catalog use, and as the
# character a model may answer with.
_QUOTE_MARK = r"(?:&#821[67];|&#822[01];|[‘’“”])"
_CJK_BRACKET = r"[「『【〔」』】〕]"
_NESTED_QUOTES = re.compile(
    rf"{_CJK_BRACKET}\s*{_QUOTE_MARK}|{_QUOTE_MARK}\s*{_CJK_BRACKET}"
)


def figures(text: str) -> set[str]:
    """Digit runs in a line, whichever letter they are sitting on — the number rule a language pass needs.

    :func:`scripts.docwriter.spans.numbers` finds whole numeric *tokens*, which is the right thing for a
    prose rewrite and the wrong thing for a translation. The corpus writes `Total tokens (24h)`, and
    `docs/terminology.md` rules `24 小时总计 Tokens` for it: under the whole-token reading the English
    carries **no** number (the digits are glued to a unit letter, so there is no word boundary around
    them) and the answer carries one, so the guide's own ruling was refused for inventing a figure it was
    handed. A run of digits is the figure; a language may put a space between it and what it counts.

    Everything the rule guarded stays guarded: a dropped `3650`, a `1.5` rounded to `1`, a `50 %` that
    becomes `5 %`. What it stops guarding is a unit letter, which is prose in every language but ours.
    """
    return set(_FIGURE_RE.findall(text))


# Cardinals English spells out, and the value each one states.
_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
          "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
         "ninety": 90}
_MAGNITUDES = {"hundred": 100, "thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000}
_NUMBER_WORDS = {**_UNITS, **_TENS, **_MAGNITUDES}
_NUMBER_WORD_ALT = "|".join(sorted(_NUMBER_WORDS))
_NUMBER_RUN_RE = re.compile(rf"\b(?:{_NUMBER_WORD_ALT})(?:[ -]+(?:{_NUMBER_WORD_ALT}))*\b", re.I)


def _run_value(run: str) -> str | None:
    """The figure one run of number words states, or None if it is not a readable one.

    Longest-name-first is not needed here because the runs are split on whitespace, but the arithmetic is:
    `two hundred` is 200 and `per thousand` is 1000, which is what the copy in this corpus actually says.
    A magnitude with nothing before it is the bare unit — `a million tokens` states 1,000,000.
    """
    total = current = 0
    for raw in re.split(r"[ -]+", run.casefold()):
        word = raw.strip(",.;:")
        if word in _UNITS or word in _TENS:
            current += _NUMBER_WORDS[word]
        elif word == "hundred":
            current = (current or 1) * 100
        elif word in _MAGNITUDES:
            total += (current or 1) * _MAGNITUDES[word]
            current = 0
        elif not word:
            continue
        else:
            return None
    return str(total + current)


def spelled_figures(text: str) -> set[str]:
    """The figures a line states **in words**, as the digit each one is worth.

    English spells small counts out, and every language this corpus is translated into writes them as
    digits: `The same milliseconds mean different things at one waiter and at twenty` becomes 1 and 20,
    `Each bar covers one hour` becomes 1 小时, `%(prefill)s ms per thousand characters` becomes 1000. 127
    of the 1,145 message ids state a figure this way, and the added-figure rule read every one of those
    digits as invented — `numbers added: 1, 20` on a line whose own English said 1 and 20 (#558's second
    `zh-Hans` run, which lost entries this way).

    This is the licence half of the number rule, and only that half. The `figures` reading stays what an
    answer may not *lose*, because a spelled-out English number may come back as 三 or 三十五 and a
    language is not wrong for writing its own numerals: requiring digits would be the check choosing a
    register. A digit with no English counterpart at all — `a few requests` answering 3, an `Errors`
    header answering 24 — is still refused, because no word in this table is in the line.
    """
    out: set[str] = set()
    for match in _NUMBER_RUN_RE.finditer(_prose_only(text)):
        value = _run_value(match.group(0))
        if value is not None:
            out.add(value)
    return out


def check_pair(
    source: str, translated: str, brief: briefs.Brief, *, msgid: str | None = None
) -> Verdict:
    """Every check on a translation that is already in the shape a page renders.

    Split out of :func:`validate` because a *committed catalog* holds restored text, not the model's
    marker-bearing answer, and it has to be judged by the same rules that decided which answers could
    be written into it. Four separate guards over the shipped file each carried a copy of one rule, and
    the copy for keep-terms had only one direction in it — which is how twelve entries, `Tokens` among
    them, sat in a catalog at 100 % claiming `Tok/s` for a count. One implementation cannot do that.

    ``source`` and ``translated`` are compared as bytes, per kind since #560's ruling: the markup kind
    — tags, entities, `<code>` elements — byte-identical and in the English order, so a protected span
    whose *contents* moved (`<code>fastest</code>` rendered under a column that means cheapest) is a
    failure here even though the tag count is perfect; the named kind — `%(...)s` — as a multiset,
    because the name travels with its value and its position cannot hold the wrong thing.

    ``msgid`` is the entry's message id, and the judge needs it for two rules. The ids a brief declares
    as measurement headers may be answered as "the English, plus flavour", and no other entry may. And the
    id is the key into `docs/terminology.md`: which keep terms this entry is held to, which whole wording is
    ruled for it, and which English word a *Never write* column is wrong for. A caller that does not name
    an id gets the stricter reading, because nothing is exempt.
    """
    hard: list[str] = []
    soft: list[str] = []
    # The rulings `docs/terminology.md` holds for this brief's locale, and the keep list *this entry* is
    # held to: the locale-wide words plus the brief's own, minus the ones this id's row overrides. A brief
    # with no guide — Pirate, whose rulings are a flavour brief in `briefs.py` — is unchanged by any of it.
    guide = terminology.guide_for(brief.terminology_locale)
    keeps = brief.keep_terms if guide is None else guide.keeps_for(msgid, brief.keep_terms)
    # The whole-id ruling for this entry, if the guide holds one (#567). Looked up once because two rules
    # read it: the digit-run check below licenses the figures the row's target states, and the ruled-wording
    # check further down refuses any answer that is not the row's target. A caller that names no id gets no
    # row, the stricter reading.
    row = guide.entry(msgid) if guide is not None and isinstance(msgid, str) else None

    if not translated.strip():
        hard.append("the answer is empty")
    expected_spans = _PROTECTED.findall(source)
    written_spans = _PROTECTED.findall(translated)
    # #560's ruling (comment 23240) splits the span contract by what the span *is*. A named
    # placeholder's name travels with its value, so its position in the answer is not load-bearing —
    # it cannot end up holding the wrong thing — and Chinese frequently says the window before the
    # count; those spans are compared as a multiset. A tag, an entity or a `<code>` element carries
    # meaning by where it sits — `<code>fastest</code>` under the column that means *cheapest* is a
    # page that lies — so those keep the byte-identical, English-order contract. What the old
    # one-sentence rule was defending does not exist for named spans; what remains for both kinds is
    # that every span the line had comes back exactly as many times as it had it, and none it did
    # not have.
    expected_named = [one for one in expected_spans if _NAMED_SPAN.fullmatch(one)]
    written_named = [one for one in written_spans if _NAMED_SPAN.fullmatch(one)]
    if Counter(expected_named) != Counter(written_named):
        lost = Counter(expected_named) - Counter(written_named)
        added = Counter(written_named) - Counter(expected_named)
        if lost:
            hard.append(f"named spans lost: {', '.join(sorted(lost))}")
        if added:
            hard.append(f"named placeholders the line never had: {', '.join(sorted(added))}")
    expected_ordered = [one for one in expected_spans if not _NAMED_SPAN.fullmatch(one)]
    written_ordered = [one for one in written_spans if not _NAMED_SPAN.fullmatch(one)]
    if expected_ordered != written_ordered:
        # Order and count are a markup contract, not a preference: `<a href="…">` belongs to its
        # `</a>`, and a `<code>` moved between two code spans tells a reader to submit something the
        # router will refuse.
        if sorted(written_ordered) == sorted(expected_ordered):
            hard.append("protected spans moved out of order")
        else:
            lost = Counter(expected_ordered) - Counter(written_ordered)
            added = Counter(written_ordered) - Counter(expected_ordered)
            if lost:
                hard.append(f"protected spans lost: {', '.join(sorted(lost))}")
            if added:
                hard.append(f"markup the line never had: {', '.join(sorted(added))}")

    # A quote wrapped twice. The corpus quotes a name with HTML entities (`&#8220;no such route&#8221;`),
    # and those entities are protected spans whose *contents* are prose — so a Chinese answer restates the
    # words inside them, which is right, but it may also put a CJK bracket pair around the whole span. The
    # page then prints 「“no such route”」: two quotation marks around one name, and no Chinese console does
    # that. 6 of the second `zh-Hans` run's accepted entries were shaped this way (#558). A bracket quoting
    # a name the English does *not* quote — 「错误 / 不支持」这一列, which `docs/terminology.md` rules as an
    # answer — is one pair of quotes, and is not refused.
    if _NESTED_QUOTES.search(translated):
        hard.append("quotes nested: a CJK bracket wrapped a span the English already quotes — quote it once")

    lost_figures = figures(source) - figures(translated)
    # The two directions are not symmetric, and the asymmetry is the language fact: a figure the English
    # wrote in digits must survive, and a digit the English never stated — in digits or in words — may not
    # appear. `spelled_figures` is the second half, which the digit reading could not see (#558).
    #
    # A *Ruled entries* row states the figures of the id it rules, and the added side yields to them
    # (#567 decision 1+3): `Last hour` is ruled `最近 1 小时`, and the 1 is the window the label names —
    # a digit the English never wrote, licensed by the table that rules the wording, read here as data the
    # way `keeps_for` reads the *Overrides* column. The ruling goes in the table, not in the matcher, and
    # no inverse numeral-reading table is built: the check still sees digit runs, and a spelled small count
    # passes because it carries no digits, exactly as #564's fix intends. Only the added side needs the
    # licence — an answer that is not the row's target is refused by the ruled-wording check below, so the
    # lost side never meets a wording the table did not choose.
    ruled_figures = figures(row.target) if row is not None else set()
    added_figures = figures(translated) - figures(source) - spelled_figures(source) - ruled_figures
    if lost_figures:
        hard.append(f"numbers dropped: {', '.join(sorted(lost_figures))}")
    if added_figures:
        hard.append(f"numbers added: {', '.join(sorted(added_figures))}")

    # The two directions of one rule, and the second is the one that actually bit: `Tokens` came back as
    # `Tok/s, arrr`, and four tooltips that said "completion tokens" said "completion Tok/s". A term on the
    # keep list is a unit or a product name — it is not prose, so it may not move in *either* direction.
    # Putting one in where the English had none makes a column state a measurement it does not hold, which
    # is the same class of failure as a number appearing out of nowhere, and checked the same way.
    #
    # `keeps` is the list **this entry** is held to, and that is the half #533's `token` ruling needs:
    # *Overrides* in `docs/terminology.md` says which locale-wide keeps a given id is exempt from, and a
    # keep list that cannot be overruled per id can only ever get half of `token`'s senses right.
    said, wrote = _keeps_sides(source, translated, keeps)
    lost_terms = said - wrote
    if lost_terms:
        hard.append(
            f"terms to keep were translated: {', '.join(sorted(lost_terms))}"
            + ("" if guide is None else " — unless this id's own row in docs/terminology.md rules it as "
               "an exception, in which case that row is what needs writing")
        )
    added_terms = {
        term for term in wrote - said
        if not brief.may_introduce(source, term)
    }
    if added_terms:
        hard.append(
            f"terms the English never used appeared: {', '.join(sorted(added_terms))} — the English's "
            "own wording for that idea is the wording to keep; the keep list is only for terms it used"
        )

    # The strict half of #533's decision 2, which #550 approved and this is the build of. Refusing the
    # whole-line echo left a hole the same width as the rule: an answer that translated the sentence and
    # left one English word in it (`每个请求的 token 数` for "tokens per request") passed, because both
    # flourish rules walk ASCII words and :func:`english_left_standing` needs **every** English word to
    # survive. Over ~1,100 entries that is a catalog quietly re-importing English one word at a time, with
    # only a person's eyes between it and a reader — which is the failure the guide exists to make
    # reviewable, so the guide is what decides what is allowed here, and only a brief that names a guide is
    # held to it. Pirate is not: #498 rules a flavour locale may clothe the English, and its answers are
    # Latin, so the rule has nothing to say about them.
    #
    # `soft`, like the identical-answer rule beside it, because it is a statement about the *locale*: the
    # entry is blocked either way, and the fix is a row in `docs/terminology.md` rather than a re-draw. The
    # ids a brief licenses wholesale — a measurement header, a protocol name — are exempt, because for those
    # the English is the answer another rule already permits.
    if guide is not None and in_other_script(translated) and msgid not in (brief.name_ids | brief.unit_headers):
        stray = latin_not_declared(source, translated, guide, keeps)
        if stray:
            named = ", ".join(f"`{one}`" for one in stray[:8])
            rest = f" and {len(stray) - 8} more" if len(stray) > 8 else ""
            soft.append(
                f"the answer leaves {named}{rest} in Latin, and nothing in this locale declares those words. "
                "A Latin word is permitted by exactly four things: *Kept Latin* in docs/terminology.md, a "
                "*Kept shapes* rule covering it where it sits, a *Ruled entries* row this line names the "
                "figure of, or the brief's `name_ids`. Translate it — or, if the reader types that word rather "
                "than reads it, so a translation would not match what they paste back, or if this line names a "
                "figure a Latin header names, add the row in docs/terminology.md that says so"
            )

    # Only the translator's own characters, which means both sides have the *source's* spans taken out
    # rather than each side having whatever spans it happens to hold lifted. A `<` that came back from a
    # `<strong>` the English declared is not markup anyone added; a `<b>` the translator wrote stays in
    # the text to be seen, even though the span pattern would otherwise match it and tidy it away.
    written = _without_spans(source, translated)
    already = set(_without_spans(source, source))
    added_markup = [c for c in MARKUP_CHARS if c in written and c not in already]
    if added_markup:
        hard.append(f"markup characters added: {' '.join(added_markup)}")

    # A name is not prose: `OpenAI /v1` and `Anthropic Messages` are the two API shapes the router speaks,
    # and `%(seconds)ss` is a duration rendered without a word. Refusing the English for those asks the
    # author to invent a protocol name, which is worse than English and is what a locale that must keep
    # Latin identifiers — model ids, `buncha.ai` — would hit on every one of them.
    if translated == source and msgid not in brief.name_ids:
        soft.append("the answer is the English unchanged")
    # The near-echo the identical rule above cannot see, and the shape #498's author actually produced:
    # the line back with a flourish attached, which is not the English byte-for-byte and translates nothing
    # either. Exempt only for the ids the brief declares as measurements — see `flourish_tail`.
    tail = ""
    if msgid not in brief.unit_headers:
        tail = flourish_tail(source, translated) or english_head(source, translated)
    if tail:
        soft.append(
            f"the answer is the line it was given with decoration bolted on: `{translated}` is the English "
            f"`{source}` plus `{tail}`, and a tail is not a translation. Name what the line names in your "
            "own style — every word of it, from its first word — rather than handing the English back with "
            "something on the end"
        )
    # A non-Latin answer that leaves the English standing, which both flourish rules are blind to
    # (#533's decision 2). Same class as the identical answer beside it — it makes the *locale* wrong
    # rather than the page, so it is `soft`, and `soft` still blocks the entry: nothing here is a
    # licence to ship English onto a Chinese page. `name_ids` is the permission for an id whose correct
    # answer *is* English text.
    standing = () if msgid in brief.name_ids else english_left_standing(source, translated, brief, keeps)
    if standing:
        named = ", ".join(f"`{one}`" for one in standing[:8])
        rest = f" and {len(standing) - 8} more" if len(standing) > 8 else ""
        soft.append(
            f"the answer hands the English back and appends its own words to it: `{translated}` still "
            f"says {named}{rest} in English, so the page reads English with decoration around it. Rewrite "
            "the line from its first word. If a surviving word is something the reader types back rather "
            "than prose — a unit, a product name, a protocol — declare it in the brief's `keep_terms` "
            "(or this id in `name_ids`), which is one edit to the brief and not another draw"
        )
    # The guide binds here, which is the whole point of #538 writing it as data. `docs/terminology.md` is
    # already in the ask through `glossary_block`, but a prompt that *shows* a ruling while the judge
    # ignores it is the drift that file exists to prevent: an answer using 词元 or 伺服器 would reach the
    # catalog, and the only thing that noticed would be a guard over the shipped file, after the run, on a
    # page nobody had read. Three separate rulings, three separate reasons, because the fix differs for
    # each: re-word the line, or write the wording the guide chose, or stop using a word the guide says is
    # wrong for *this* English word. Only a brief that names a guide is held to any of it.
    if guide is not None:
        if row is not None and translated != row.target:
            soft.append(
                f"docs/terminology.md rules this whole id as {row.target!r}, and that is the wording the "
                "page prints: answer with it rather than a synonym of it, which would put two names on one "
                "thing" + (f" (ruled because: {row.why})" if row.why else "")
            )
        banned = guide.banned_in(translated)
        if banned:
            named = "; ".join(f"{one} — {why}" if why else one for one, why in banned[:4])
            rest = f"; and {len(banned) - 4} more" if len(banned) > 4 else ""
            soft.append(
                f"this locale bans {named}{rest}: that list is a ruling about what the locale may say at "
                "all, so the word is not a synonym a reviewer would accept"
            )
        wrong = guide.avoided_in(source, translated)
        if wrong:
            named = ", ".join(f"{one} (say {instead})" for one, instead in wrong[:4])
            soft.append(
                f"the guide rules a different word for what this line says: {named}. That column names the "
                "word that is wrong for *this* English word, not a locale-wide ban — 请求 is the ruling for "
                "`request` and the wrong answer for `call`"
            )
    # A longer echo, and the one the identical rule cannot see: on a tooltip the model often writes the
    # wording it was given *and* the wording it prefers, on two lines, and the answer parser joins them
    # into one entry. The result is not identical to the English, sits inside the length budget for a
    # sentence, and puts two paragraphs on a page. 60 characters is where "contains the whole source"
    # stops being an accident: `Yer Olde Servers` contains `Servers`, and a units header flavoured as the
    # register asks — `Tok/s (live), arrr` — contains `Tok/s (live)`.
    #
    # It is said once, and the choice of which is said is a real distinction. A tail that re-says the
    # English — sharing its words — is a second wording, and the model has to throw one away. A tail that
    # adds only words the English never used is decoration, and the model has to re-word from the front.
    # Tell it the wrong one and the entry never escapes: a model told it "carries the English and the
    # translation" answers `...endpoint, yarr`, is told it "carries both", drops the tail, and hands back
    # the English unchanged.
    hedge = len(source) >= 60 and source in translated and _repeats_the_english(source, tail)
    if hedge:
        hard.append(
            "the answer carries the English sentence as well as the translation — pick one wording and "
            "give only that"
        )
    budget = brief.budget(source)
    if len(translated) > budget:
        soft.append(f"too long for what it is: {len(translated)} characters, limit {budget}")
    return Verdict(hard=tuple(hard), soft=tuple(soft))


def system_prompt(brief: briefs.Brief) -> str:
    """The brief as the model reads it: its voice, the register of the lines, and the contract."""
    kept = ""
    if brief.keep_terms or brief.abbreviations:
        shortened = "; ".join(
            f"`{term}` stands for “{gloss}”" for term, gloss in sorted(brief.abbreviations.items())
        )
        licence = (
            f" {shortened} — where the English writes that out, you may use the short form. Every other "
            if shortened
            else " "
        )
        # A locale ruled in `docs/terminology.md` names its non-prose words there, not here (#538), so the
        # ask points at the rulings instead of repeating them — while the abbreviation licence still has to
        # be *said*, because a run that is refused for introducing `Tok/s` it was never allowed to write
        # spends its retries on a permission it cannot see.
        named = (", ".join(f"`{term}`" for term in sorted(brief.keep_terms)) if brief.keep_terms
                 else "the words the rulings below keep in Latin")
        kept = (
            "- Some words are **not prose**: "
            + named
            + ". Where the English uses one, put it back exactly as written,"
            + licence
            + "and never where the English said something else: these name a specific measurement or a "
            "product, so swapping one in for the words the English used re-labels what the page is "
            "showing.\n"
        )
    flourish = ""
    if brief.unit_headers:
        # Named in the ask rather than only in the judge, so the model is not asked three times for the same
        # thing it was never told about. The list is printed rather than described: "leave the units alone"
        # is a rule a model can guess wrong about on `Avg queue wait (ms)`, and the ids are 27 lines out of
        # 1,115, which costs a fraction of the prompt.
        declared = ", ".join(f"`{one}`" for one in sorted(brief.unit_headers))
        flourish = (
            "- **A flourish is not a translation.** For any line — a chip, a column header, a button, a "
            "whole tooltip — the cheapest wrong answer is the English you were given with a flavour word "
            "bolted on the end, and that answer is refused: `Error rate, matey` translates nothing, and so "
            "does a sentence that ends `..., matey.` Re-word every word of it, from the first word, in your "
            "own voice. "
            f"{declared} are the only lines you may answer that way: each is a measurement and its unit, so"
            " renaming one would make a column claim a figure it does not hold.\n"
        )
    names = ""
    if brief.name_ids:
        # The one place the ask *asks for* the English, and why: these ids name a protocol or a format, so
        # there is nothing to re-word and every flavour word on them is a wrong label. Without this the
        # model does what it did #498's run — `OpenAI /v1, arrr` — because the only rule it was told was
        # "never hand back the English", and it obeys by stamping on rather than by thinking.
        #
        # The prose form is what gets printed, because that is what the model is being shown: the ask hands
        # it `[[P0]]s` for `%(seconds)ss`, and naming the id it cannot see invites it to "restore" the
        # placeholder text it was told to keep, which is the marker error the checks then refuse.
        listed = ", ".join(f"`{protect(one).prose}`" for one in sorted(brief.name_ids))
        names = (
            "- **Some lines are names, not things to say.** " + listed + " name an API shape or a printed"
            " format: answer each of those with exactly the line it is, with nothing added, because the page"
            " has to print the name a reader types back. Everything else still has to be re-worded.\n"
        )
    glossary = ""
    if brief.terminology_locale:
        # Read from `docs/terminology.md` on every call rather than copied into a brief: the guide is where
        # a word is decided, so a brief that restated it would be a second answer to change. A model that
        # has never seen the rulings re-invents them — which is how #533's pilot wrote 驻留地 — and a judge
        # that only checks the brief would pass it.
        #
        # The strict-keep rule is said here as well as judged there (#550), for the reason the flourish rule
        # beside it was: a model that is refused for a shape it was never told about spends its retries on
        # the same shape. Naming it *after* the rulings are printed is what makes it answerable — the list
        # below is the permission, so the model does not have to guess which Latin survives.
        block = terminology.glossary_block(brief.terminology_locale)
        glossary = (
            "\nThe words this project has already ruled for this language. Use them; do not invent an "
            "alternative, and never a word listed as one not to write:\n"
            + block
            + "\n"
            "- **Latin has to be allowed, not merely left.** Every word of a line is yours to write in this "
            "language, and the only Latin that may stand in it is what the rulings above permit: a kept word, "
            "a literal inside `<code>`, a settings key or refusal code, a header name as the wire spells it, "
            "a figure with its unit on it, a language tag, and the unit of a figure the rulings above answer "
            "in Latin — a line about the `Completion Tokens` column keeps `Tokens`, because that is the word "
            "the reader is looking at in the header above it. A line that names no ruled figure translates the "
            "unit: 每个请求的令牌数 for `tokens per request`. Translating the sentence and leaving one English "
            "word in it is a page half translated, and it is refused.\n"
        )
    return (
        f"You translate an admin interface's copy from English into {brief.language}.\n\n"
        "The style you are writing in:\n"
        f"{brief.voice}\n\n"
        "About the lines you are given:\n"
        f"{brief.register}\n"
        f"{kept}{flourish}{names}{glossary}"
        "- A line may carry `[[Pn]]` markers. Each one stands for text that is not yours — a value the "
        "program fills in, a literal inside `<code>`, an HTML tag, an entity. Every marker in a line "
        "must appear in your answer for that line exactly once, and never invent one. Where a marker "
        "may sit depends on what it stands for: a marker for a value the program fills in — a "
        "`%(name)s`-shaped placeholder — may sit wherever your language reads best, because the name "
        "travels with its value and its position carries nothing; a marker for a tag, an entity or a "
        "`<code>` literal keeps the position the English line has it, because those spans carry "
        "meaning by where they sit and the check reads the answer as bytes. Carry the **marker**, "
        "never the text behind it: writing `<strong>` or `%(count)s` yourself puts markup on the page "
        "that the program cannot place, and it is refused.\n"
        "- Say exactly what the English says: add no facts, features, limits or claims, drop nothing, keep "
        "every number. A number the English spells out is still that number written as digits — a count is "
        "written in digits in most of the languages here — and inventing one the English never stated, in "
        "either form, is a claim the page does not make.\n"
        "- A marker may be a **quotation mark** (`&#8220;` or `&#8221;`): the English is quoting a name, and "
        "the words between the two marks are yours to translate. **Quote it once** — do not put 「」 around "
        "that pair, and do not put 「」 inside it, because the page then prints one name inside two sets of "
        "quotes. A name the English does *not* quote may be bracketed in this language's own brackets.\n"
        "- Answer with the numbered lines only: one per input line, the same numbering, no preamble, no "
        "quotes around a line, no markdown fence. **One answer per line** — a fragment given out of "
        "context may invite two candidate wordings, and picking between them is your job, not the "
        "reader's.\n"
    )


def user_prompt(lines: Sequence[Line], brief: briefs.Brief, feedback: Sequence[str] = ()) -> str:
    """The numbered ask, with each line's protected spans spelled out under it.

    The legend is **inline per line**, and that placement is the whole point. A batch-wide legend
    numbered across all sixteen lines — which is what this used to be — describes markers the line does
    not contain, because `Guarded.restore` checks each answer against *that line's* spans and nothing
    else: a model following the legend would place `[[P7]]` where line 11 asked for `[[P0]]`, and the
    check that is supposed to protect the interpolation is the one that refuses it. Say what each line's
    own markers stand for and both sides of the contract agree.
    """
    parts = [
        f"Translate each numbered line below into {brief.language}. One answer line per input line, "
        "with the same numbering.",
    ]
    if brief.examples:
        parts.append(
            "Lines already in the target style, so you can hear the register:\n"
            + "\n".join(f"EN  {src}\n    {out}" for src, out in brief.examples)
        )
    parts.append(
        "Lines, each with what its own markers stand for:\n"
        + "\n".join(_render(index, line) for index, line in enumerate(lines, 1))
    )
    if feedback:
        parts.append(
            "An earlier answer for some of these lines was rejected for the reasons below. Do not "
            "repeat those mistakes:\n" + "\n".join(f"- {one}" for one in feedback)
        )
    return "\n\n".join(parts)


def _render(index: int, line: Line) -> str:
    """One ask line, with its own protected spans and, for a plural form, which count it serves.

    The count note goes in the same parenthetical as the markers rather than at the end of the line:
    the corpus's plural ids run to 450 characters and a bracket after one is where a model stops
    reading — and the failure it names is the model answering both forms with the same sentence, which
    is exactly what a line that long invites.
    """
    notes: list[str] = []
    if line.guarded.spans:
        notes.append(", ".join(
            f"{PLACEHOLDER.format(index=span_index)} = {span}"
            for span_index, span in enumerate(line.guarded.spans)
        ))
    if line.forms > 1:
        notes.append(
            "form {} of {}: this is what the page prints when the count is {}, so carry the count in "
            "the words — a flourish on the end is not a plural".format(
                line.form + 1, line.forms, "ONE thing" if line.form == 0 else "more than one",
            )
        )
    out = [f"{index}. {line.source}"]
    if notes:
        out.append(f"   ({'; '.join(notes)})")
    return "\n".join(out)


def parse_answer(content: str, expected: int) -> list[str]:
    """The model's answer as ``expected`` strings, or :class:`AuthorError` when it does not line up.

    Alignment is verified rather than assumed, because a batched ask fails silently: a model that skips
    line 4 hands every entry below it its neighbour's translation, and nothing about the resulting
    catalog looks wrong.
    """
    text = content.strip()
    if text.startswith("```"):
        _, _, rest = text.partition("\n")
        text = rest.rsplit("```", 1)[0]
    found: list[str] = []
    for raw in text.splitlines():
        match = _ANSWER_LINE.match(raw)
        if match and int(match.group(1)) == len(found) + 1:
            found.append(match.group(2).strip())
        elif found:
            found[-1] = f"{found[-1]} {raw.strip()}".strip()
    if len(found) != expected:
        raise AuthorError(
            f"the answer had {len(found)} lines for {expected} lines asked, so it does not line up"
        )
    return [_clean(one) for one in found]


def _clean(text: str) -> str:
    for quote in ('"', "'", "`"):
        if text.startswith(quote) and text.endswith(quote) and len(text) > 1:
            text = text[1:-1].strip()
    return text


# Brackets left empty when an echoed legend is dropped, so the tidy-up does not leave punctuation a page
# would print. The typographic pairs are not decoration added here: the first `zh-Hans` run (#558) echoed
# the legend inside fullwidth parentheses, the exact-fragment removal took the legend out, and the answer
# landed in the catalog as a full stop followed by an empty pair — a sentence with an empty Chinese bracket
# on it. A model writes the brackets of the language it is writing in, so the cleanup has to know them.
# Only an *empty* pair is removed, which is why a legitimate `「就绪」` or `(<code>%(ratio)s</code>)` is
# untouched.
_EMPTY_BRACKETS = re.compile(
    r"[\({\[（【「『〈｛][ \t]*[\)}\]）】」』〉｝]"
)


def _drop_legend(answer: str, line: Line) -> str:
    """``answer`` with the ask's own annotation off it, when the model copied that back.

    `_render` prints `([[P0]] = %(ratio)s)` under a line to say what its markers stand for, and on a
    two-token line the model sometimes answers *with* it — #498's run did exactly that on the shortest ids
    in the corpus, twice over. `restore` then reads the marker twice and refuses the entry for duplicating
    a marker it used once, which is the worst kind of refusal: the reason sends the model back to produce
    the same output again, and the entry never gets a translation.

    Removal is by exact fragment, not by pattern, and the fragments are known because this file wrote them
    for this line and no other. A pattern cannot work here — the span `%(ratio)s` holds the very brackets a
    pattern would have to reach across — and a pattern that guessed would risk eating wording a real
    translation has.
    """
    out = answer
    for index, span in enumerate(line.guarded.spans):
        out = out.replace(f"{PLACEHOLDER.format(index=index)} = {span}", "")
    return " ".join(_EMPTY_BRACKETS.sub("", out).split())


def translate_lines(
    lines: Sequence[Line],
    *,
    brief: briefs.Brief,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float,
    client: httpx.Client | None = None,
    feedback: Sequence[str] = (),
    temperature: float = TEMPERATURES[0],
) -> list[str]:
    """One call, one answer per line, with the markers still in the answers."""
    source_chars = sum(len(line.source) for line in lines)
    try:
        answer = gemma.complete(
            "",
            base_url=base_url,
            api_key=api_key,
            model=model,
            context=f"Interface copy for {brief.language}.",
            timeout=timeout,
            client=client,
            system=system_prompt(brief),
            # A truncated answer is not a translation of the last line, it is half of one, and
            # `complete` refuses that rather than returning it. The budget is the source's own size
            # plus the slack a target language takes.
            max_tokens=min(gemma.DOCUMENT_MAX_TOKENS, max(160, int(source_chars * 1.4) + 120)),
            user_prompt=user_prompt(lines, brief, feedback),
            # Above the docwriter's 0.3, which is what a clarity pass wants and would make a flavour
            # pass read as the original with two words changed — the exact outcome #498 replaced.
            temperature=temperature,
        )
    except gemma.RewriteError as exc:
        raise AuthorError(str(exc)) from exc
    return parse_answer(answer, len(lines))


def _candidate(line: Line, answer: str) -> str:
    """The text to *record* for one model answer (#562).

    Restored where the restore is possible, because that is the string a person can read and compare
    against the guide's ruling; the raw answer where it is not, because a line that came back without
    its markers has no restored form and the raw text is the only honest record of what happened.
    Recording the raw answer everywhere would bury every real refusal under `[[P0]]` markers, which is
    the shape the 31 均值 refusals had to be reconstructed from by hand.
    """
    try:
        return line.guarded.restore(_drop_legend(answer, line))
    except ValueError:
        return answer


# --- the second model (#647's adversarial loop) ---------------------------------------------------
#
# Everything above this line is a *check*: bytes, numbers, spans, the guide's rulings. It is thorough and
# it is blind to one thing — whether the sentence the model wrote **means** the sentence the English
# wrote. A translation that quietly loses a clause passes every check in this file, because nothing about
# the missing clause was ever stated as a rule: that is the shape #647 measured arriving in two shipped
# catalogs with a healthy percentage beside it, and the ticket's ruling names the answer.
#
# > A translation by gemma, then a verification by a different model.
#
# So an answer that clears the checks is put in front of a **different** model, which is asked one
# question: may a user read this? Its reason comes back into the same retry loop, which is what makes the
# pair adversarial rather than decorated — the author gets told what the reader found missing and answers
# again at a hotter temperature, and the entry that convinces nobody is refused rather than shipped.
#
# What the reviewer is *not* asked about is style. Two models given the same brief will always prefer
# different wording, and a reviewer told to prefer is a run that refuses its own catalog to the last
# attempt. It refuses for meaning: a clause lost, a claim added, a line that answers a different
# question, English left standing, a plural that is not a plural.

_REVIEW_BLOCK = "{index}. EN  {english}\n   TR  {translated}{note}"

# What counts as a reviewer saying nothing is wrong. Read the other way round — anything that is not a
# plain yes is a complaint — so a model that answers in prose, in the target language, or with a
# half-hearted "OK but" costs a retry rather than writing a translation nobody read. Failing closed is
# the right direction here: the entry stays out of the catalog and the reason is printed.
_REVIEW_OK = frozenset({
    "ok", "okay", "fine", "passed", "pass", "correct", "accurate", "right", "yes", "good",
    "no issue", "no issues", "no problem", "no problems", "looks good", "looks fine", "as is",
    "✓", "✔", "是", "没问题",
})


def parse_verdicts(content: str, expected: int) -> dict[int, str]:
    """The reviewer's answer as ``{line: what it objects to}``, for every line it objects to.

    Alignment is verified rather than assumed, exactly as :func:`parse_answer` verifies it, and for a
    worse reason: an answer list that skipped a line means the translations after that line were judged
    against their neighbours, so an unchecked entry looks vetted. A missing or repeated number is
    therefore an error, not a line that happened to please the reviewer.
    """
    verdicts: dict[int, str] = {}
    for raw in content.splitlines():
        match = _ANSWER_LINE.match(raw)
        if not match:
            continue
        index = int(match.group(1))
        if not 1 <= index <= expected:
            raise AuthorError(
                f"the reviewer answered line {index} of a {expected}-line review, so its answers "
                "do not line up with the pairs it was given"
            )
        if index in verdicts:
            raise AuthorError(f"the reviewer answered line {index} twice")
        said = match.group(2).strip().strip(".*!。").casefold()
        if said in _REVIEW_OK:
            verdicts[index] = ""
        else:
            verdicts[index] = match.group(2).strip() or "refused without saying why"
    got = len(verdicts)
    if got != expected:
        raise AuthorError(
            f"the reviewer answered {got} of {expected} lines, so this review cannot be trusted "
            "for the lines it left out"
        )
    return {index: why for index, why in sorted(verdicts.items()) if why}


class Verifier:
    """The second model, and what it cost to ask.

    Carries its own endpoint because the point of the role is that it is **not** the author's: one
    model checking its own output is the loop #647 says cannot see its own clause-dropping. It is a
    mutable object rather than a bag of arguments so that a run's cost (`calls`, `checked`,
    `overruled`) survives the trip through :func:`author_lines`, whose four-value return every caller
    and test already unpacks.
    """

    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float,
                 client: httpx.Client | None = None) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.client = client
        self.calls = 0
        self.checked = 0
        self.overruled = 0

    def review(self, blocks: Sequence[str], *, brief: briefs.Brief) -> dict[int, str]:
        """Ask the second model about each rendered pair; ``{index: reason}`` for the ones it refuses.

        ``blocks`` are pre-rendered by :func:`_review_block` so the reviewer reads the same annotation
        the author was given — which plural form a line is, and what a marker stood for — and cannot
        refuse an entry for a shape the brief itself asked for.
        """
        self.calls += 1
        try:
            answer = gemma.complete(
                "",
                base_url=self.base_url,
                api_key=self.api_key,
                model=self.model,
                context=f"Reviewing interface copy for {brief.language}.",
                timeout=self.timeout,
                client=self.client,
                system=_reviewer_prompt(brief),
                # A verdict is one short line per pair; the cap is that, plus room for a reason.
                max_tokens=min(gemma.DOCUMENT_MAX_TOKENS, 80 * len(blocks) + 120),
                user_prompt=_review_ask(blocks, brief),
                temperature=REVIEW_TEMPERATURE,
            )
        except gemma.RewriteError as exc:
            raise AuthorError(f"the reviewer did not answer: {exc}") from exc
        verdicts = parse_verdicts(answer, len(blocks))
        self.checked += len(blocks)
        self.overruled += len(verdicts)
        return verdicts


def _review_block(index: int, line: Line, translated: str) -> str:
    """One pair as the reviewer reads it: English, answer, and the annotation the author was given."""
    notes: list[str] = []
    if line.guarded.spans:
        notes.append("the text these markers stand for: " + ", ".join(
            f"{PLACEHOLDER.format(index=span_index)} = {span}"
            for span_index, span in enumerate(line.guarded.spans)
        ))
    if line.forms > 1:
        notes.append(
            "this is form {} of {}, the wording the page prints when the count is {}".format(
                line.form + 1, line.forms, "ONE thing" if line.form == 0 else "more than one",
            )
        )
    return _REVIEW_BLOCK.format(
        index=index, english=line.raw, translated=translated,
        note=("\n   NOTE " + "; ".join(notes)) if notes else "",
    )


def _reviewer_prompt(brief: briefs.Brief) -> str:
    return (
        f"You review machine translations of an admin interface into {brief.language}. You did not "
        "write them and you are not being asked to improve them: you are being asked whether a user may "
        "read this answer instead of the English.\n\n"
        "For each numbered pair answer **one line**, with the same numbering:\n"
        "  n. OK\n"
        "  n. <what is wrong, in a few words>\n"
        "There is no third shape. Answer every line: the check is the pair of them, and a line you did "
        "not answer is a line nobody read.\n\n"
        "Refuse a pair for one of these, and only these:\n"
        "- The answer leaves something the English says out: a clause, a qualifier, a warning, a number. "
        "Say which.\n"
        "- The answer says something the English does not: a fact, a feature, a limit, a figure. Say "
        "which.\n"
        "- The answer answers a different question than the English asks, or labels something the "
        "English does not label.\n"
        "- The answer is the English, or the English with one word changed, rather than a translation.\n"
        f"- For a pair marked as a plural form, the two forms do not actually differ in {brief.language} "
        "the way the English pair does.\n\n"
        "Do **not** refuse wording you would merely write differently. A bolder word, a shorter "
        "sentence, another flavour, a marker moved where the target language reads better: those are "
        "translations, and refusing them turns a catalog into a retry loop. Style is the author's job; "
        "meaning is yours.\n"
    )


def _review_ask(blocks: Sequence[str], brief: briefs.Brief) -> str:
    return (
        f"Review these {len(blocks)} pairs — EN is the English source, TR is the {brief.language} "
        "answer about to be published. One numbered verdict per pair.\n\n" + "\n".join(blocks)
    )


def author_lines(
    lines: Sequence[Line],
    *,
    brief: briefs.Brief,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float,
    client: httpx.Client | None = None,
    attempts: int = ATTEMPTS,
    verifier: Verifier | None = None,
) -> tuple[list[str | None], list[tuple[str, ...]], list[str | None], int]:
    """Translate a batch and check every answer.

    Returns one entry per line — the translation, or None where nothing the model gave passed — the
    reasons a line was refused, empty for the lines that passed, **what the model wrote** for each line
    that the checks saw (#562), and the number of completions the batch asked for. The third value is
    what makes a refusal readable after the run: a reason alone cannot tell 均值 from 平均值, and
    #558's fix turned on that difference. It is the *last* answer the line got, accepted or not — a
    plural pair refused for its two forms is a refusal of both, and only the two texts together say why.
    None where the endpoint never answered (a 503, a timeout): no text was written, so none is claimed.
    That fourth number is what the run reports as its cost: a batch that failed once and settled on the
    retry is two calls, and a reader budgeting against a loaded endpoint has to see the two, not the batch.

    Pass `verifier` and every answer the checks accept is put in front of a **second model** before it
    counts as accepted (#647's ruling: author → verify → guard). Its reason goes into the same `reasons`
    the deterministic checks write, so the retry, the rising temperature and the report all treat a
    reviewer's refusal as a refusal — which is the whole value of putting it there rather than after the
    loop: the author gets to answer the objection instead of being overruled after its attempts are spent.
    The verifier's own calls are not in that fourth number; they are on the :class:`Verifier`, because a
    reader budgeting two models has to see the two separately.
    """
    accepted: list[str | None] = [None] * len(lines)
    reasons: dict[int, tuple[str, ...]] = {}
    tried: dict[int, str] = {}
    seen: dict[int, tuple[str, str | None]] = {}
    asked = 0
    for _attempt in range(attempts):
        pending = [index for index, text in enumerate(accepted) if text is None]
        if not pending:
            break
        ask = [lines[index] for index in pending]
        feedback = [
            f"“{line.raw}” was refused: {'; '.join(reasons[index])}"
            for index, line in zip(pending, ask, strict=True)
            if index in reasons
        ]
        asked += 1
        try:
            answers = translate_lines(
                ask, brief=brief, base_url=base_url, api_key=api_key, model=model,
                timeout=timeout, client=client, feedback=feedback,
                temperature=TEMPERATURES[min(_attempt, len(TEMPERATURES) - 1)],
            )
        except AuthorError as exc:
            for index in pending:
                reasons[index] = (str(exc),)
            continue
        for index, line, answer in zip(pending, ask, answers, strict=True):
            verdict = validate(line, answer, brief)
            # Recorded whether or not this answer passed: the last thing the model wrote is what a
            # refusal has to quote, and a plural pair can be un-accepted after both forms passed.
            tried[index] = _candidate(line, answer)
            if verdict.ok:
                accepted[index] = line.guarded.restore(_drop_legend(answer, line))
            else:
                reasons[index] = verdict.reasons
        _drop_mismatched_plurals(lines, accepted, reasons)
        if verifier is not None:
            _review_accepted(verifier, brief, lines, accepted, reasons, seen)
    # The reasons a line gathered on the way to being accepted are not a property of the result: a caller
    # reading them would report a refusal for an entry that is in the catalog. The text follows the same
    # rule — a line that is in the catalog has nothing for a report to say about it.
    return (accepted,
            [reasons.get(index, ()) if accepted[index] is None else ()
             for index in range(len(lines))],
            [tried.get(index) if accepted[index] is None else None
             for index in range(len(lines))],
            asked)


def _review_accepted(
    verifier: Verifier,
    brief: briefs.Brief,
    lines: Sequence[Line],
    accepted: list[str | None],
    reasons: dict[int, tuple[str, ...]],
    seen: dict[int, tuple[str, str | None]],
) -> None:
    """Put every answer the checks just accepted in front of the second model, and un-accept what it refuses.

    Called once per attempt, after the deterministic checks and after the plural rule has had its say: the
    reviewer is the last reader, and asking it about a text the loop is about to throw away spends a call
    on nothing.

    A line is read once per **text**, which is why `seen` remembers the string and the verdict beside it
    rather than the index. Two reasons, one of them money:

    * a text the reviewer overruled stays overruled. If the author answers again with the same sentence —
       which is what a model that has run out of ideas does — the verdict is re-applied without asking,
       rather than paying for a second opinion on bytes it already rejected;
    * a text the reviewer vetted and the plural rule then un-accepted must not come back vetted, because
       the entry the run would write is a different one from the pair that was read.

    A reviewer that cannot be parsed is not a reviewer that approves. Its lines go back to pending with
    its failure as the reason, which spends one of the batch's asks and ends, if it keeps happening, in a
    refusal that says so on the report.
    """
    fresh: list[int] = []
    for index, text in enumerate(accepted):
        if text is None:
            continue
        was, why = seen.get(index, ("", None))
        if was == text:
            if why:
                accepted[index] = None
                reasons[index] = (f"the reviewer: {why}",)
            continue
        fresh.append(index)
    if not fresh:
        return
    blocks = [
        _review_block(number, lines[index], str(accepted[index]))
        for number, index in enumerate(fresh, 1)
    ]
    try:
        verdicts = verifier.review(blocks, brief=brief)
    except AuthorError as exc:
        for index in fresh:
            accepted[index] = None
            reasons[index] = (str(exc),)
            seen.pop(index, None)
        return
    for number, index in enumerate(fresh, 1):
        why = verdicts.get(number, "")
        seen[index] = (str(accepted[index]), why or None)
        if why:
            accepted[index] = None
            reasons[index] = (f"the reviewer: {why}",)


def plural_mismatch(sources: Sequence[str], texts: Sequence[str]) -> str | None:
    """Why a plural entry's forms do not really differ, or None when they genuinely do.

    Two shapes are worth refusing, and neither is visible from one form on its own:

    * **The same sentence twice**, which is a locale that cannot say *more than one*;
    * **the same sentence wearing two flourishes** — `… models …, yarrr` and `… models …, arrr` — which
      passes the first test and still prints `1 models`. A decoration is not a plural, so the words the
      English adds *only* in its plural form (`models` where the singular says `model`) may not appear in
      the translation of the singular form. For a locale whose plural mechanism is not `-s`, the English
      word simply never shows up in its own translation, and the rule is silent.
    """
    if len(sources) < 2 or len(texts) < 2:
        return None
    if len({str(one) for one in texts}) == 1:
        return "both plural forms came back as the same sentence"
    singular, plural = sources[0], sources[1]
    english_plural_words = _alpha_words(plural) - _alpha_words(singular)
    leaked = english_plural_words & _alpha_words(str(texts[0]))
    if leaked:
        return (
            f"the singular form uses the plural word {', '.join(sorted(leaked))}: a flourish on "
            "the end of both forms is not a plural"
        )
    return None


def _drop_mismatched_plurals(
    lines: Sequence[Line],
    accepted: list[str | None],
    reasons: dict[int, tuple[str, ...]],
) -> None:
    """Un-accept a plural pair whose two forms do not really differ, so it is asked again.

    The rule is :func:`plural_mismatch`, which the committed catalog is also checked against; this is
    the half that applies it while the answer is still in flight, where a refusal can be re-asked.
    """
    by_unit: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        if line.forms > 1:
            by_unit.setdefault(line.unit, []).append(index)
    for indexes in by_unit.values():
        if any(accepted[index] is None for index in indexes):
            continue
        why = plural_mismatch([lines[i].raw for i in indexes], [str(accepted[i]) for i in indexes])
        if why:
            for index in indexes:
                accepted[index] = None
                reasons[index] = (why,)


# Letters only, on purpose: `%(count)s`, `p95` and `engine's` are not wording a plural rule can compare.
_ALPHA_RE = re.compile(r"[a-z]+")


def _alpha_words(text: str) -> set[str]:
    """The letters-only words of ``text``, lowercased: a *set*, for the plural check.

    This is not :func:`_words`, and the two must not share a name. `_words` keeps order and carries digits
    and apostrophes, because the flourish rule compares a line word by word; this one answers "does the
    singular translation use a word only the plural English has?", where order is irrelevant and `%(count)s`
    must not count as a word. It lived under the same name for two rounds of this file's history, which
    meant the flourish rule was silently reading the *set* version — no order, no digits — and an answer
    that began with the English looked like a translation.
    """
    return set(_ALPHA_RE.findall(text.lower()))


def pack(units: Sequence[Unit], *, count: int, chars: int) -> list[list[Line]]:
    """Group entries into batches, with each plural entry's two forms kept in the same one.

    Two budgets, because they bound two different things: `count` is how many lines the model has to
    hold aligned, and `chars` is how long the call is. An oversized entry gets a batch of its own
    rather than being dropped, which is the only way the corpus's 1,381-character tooltip gets
    translated at all.
    """
    batches: list[list[Line]] = []
    current: list[Line] = []
    current_chars = 0
    for unit in units:
        lines = [
            Line(unit=unit.key, form=index, forms=len(unit.forms), raw=form, guarded=protect(form))
            for index, form in enumerate(unit.forms)
        ]
        size = sum(len(line.source) for line in lines)
        if current and (len(current) + len(lines) > count or current_chars + size > chars):
            batches.append(current)
            current, current_chars = [], 0
        current.extend(lines)
        current_chars += size
    if current:
        batches.append(current)
    return batches


# --- the catalog side ----------------------------------------------------------------------------

def cache_path(locale: str) -> Path:
    return CACHE_DIR / f"{locale}.json"


def _still_accepted(key: str, entry: dict[str, object], brief: briefs.Brief) -> bool:
    """Whether a cached answer still passes the checks that are running now.

    The version stamp and the brief fingerprint say an answer was produced by *this* ask. They cannot say
    it satisfies *today's* judge, and a run that adds a check would otherwise write answers straight out
    of the cache that the new check exists to refuse — a catalog reporting 100 % under rules it never
    passed, which is #388's exemption-list failure in a different file. Re-running the checks on load is
    pure arithmetic over a thousand short strings, so the cache cannot outrun the code; `RULES_VERSION`
    stays as the cheap wholesale gate for a change the pair alone does not describe.

    ``key`` is the entry's message id, which the judge needs to know which permission applies to it. It is
    also why the declared lists in a brief are allowed to stay out of the fingerprint: adding an id to
    `Brief.unit_headers` or `Brief.name_ids` can only *admit* answers that were never cached (a refusal is
    not written to the cache), and removing one makes its stored answer fail this re-check and be asked
    again.
    """
    sources, texts = entry.get("src"), entry.get("out")
    if not isinstance(sources, list) or not isinstance(texts, list) or len(sources) != len(texts):
        return False
    english, written = [str(one) for one in sources], [str(one) for one in texts]
    if plural_mismatch(english, written):
        return False
    return all(not check_pair(one, other, brief, msgid=key).reasons
               for one, other in zip(english, written, strict=True))


def load_cache(locale: str, *, model: str, brief: briefs.Brief,
               verified_by: str | None = None) -> dict[str, dict[str, object]]:
    """Cached translations, minus anything not answering *this* brief or passing *this* judge.

    ``verified_by`` is the second model's name (#647), and it gates the cache the same way the author's
    model does: an answer that has never been read by the reviewer is not a vetted answer, so a run that
    is running with a reviewer applies nothing the reviewer has not seen. It is per entry rather than
    per file so that turning the reviewer on costs the entries still to be written and not the hundred
    that were already vetted by it, and it is deliberately not folded into `Brief.fingerprint` — the
    fingerprint is what a *translation* turns on, which is why `Brief.name_ids` and the guide binding sit
    outside it too.
    """
    path = cache_path(locale)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cache   {path}: unreadable ({exc}); starting fresh", file=sys.stderr)
        return {}
    if (
        payload.get("model") != model
        or payload.get("brief") != brief.fingerprint()
        or payload.get("rules") != RULES_VERSION
    ):
        print(
            f"cache   {path}: from model {payload.get('model')!r} under a different style brief or "
            f"an older set of checks ({payload.get('rules')!r}), so nothing in it is an answer to "
            "this ask"
        )
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}
    before = len(entries)
    for key in [one for one, value in entries.items() if not _still_accepted(one, value, brief)]:
        del entries[key]
    if before - len(entries):
        print(
            f"cache   {path}: {before - len(entries)} of {before} answers the current checks refuse, so "
            "they are asked again"
        )
    if verified_by is not None:
        before = len(entries)
        for key in [one for one, value in entries.items()
                    if not (isinstance(value, dict) and value.get("verified") == verified_by)]:
            del entries[key]
        if before - len(entries):
            print(
                f"cache   {path}: {before - len(entries)} of {before} answers have never been read by "
                f"{verified_by!r}, so they are asked again rather than written unreviewed"
            )
    return entries


def save_cache(locale: str, entries: dict[str, dict[str, object]], *, model: str,
               brief: briefs.Brief) -> None:
    path = cache_path(locale)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "locale": locale,
                "model": model,
                "brief": brief.fingerprint(),
                "rules": RULES_VERSION,
                "entries": entries,
            },
            ensure_ascii=False,
            indent=1,
        ) + "\n",
        encoding="utf-8",
    )


def _is_tool_authored(message: Message) -> bool:
    """Whether :data:`AUTHOR_MARKER` says this tool wrote the entry (#565).

    The marker is the only provenance gate there is. A `fuzzy` flag records Babel's guess about moved
    English — or the scan's flag that a person's answer went stale — not a person's consent, so it
    cannot be what decides authorship.
    """
    return any(AUTHOR_MARKER in comment for comment in message.user_comments)


def _stamp_author(message: Message) -> None:
    """Add the marker to an entry this tool just wrote. Idempotent, and additive."""
    if not _is_tool_authored(message):
        message.user_comments = [*message.user_comments, AUTHOR_MARKER]


def _written(message: Message) -> bool:
    """Whether every stored form has text — `i18n.is_translated`'s test, minus the `fuzzy` half.

    The test is on the forms and not on the container, for the reason #539 documented: Babel hands an
    untranslated plural entry the string `("", "")`, and a tuple of two empty strings is truthy.
    """
    string = message.string
    if string is None:
        return False
    forms = string if isinstance(string, tuple) else (string,)
    return bool(forms) and all(form and str(form).strip() for form in forms)


def _stored_forms(message: Message) -> tuple[str, ...]:
    """The stored msgstr as one tuple of forms, blank forms dropped; empty when nothing is written."""
    string = message.string
    if string is None:
        return ()
    forms = string if isinstance(string, tuple) else (string,)
    return tuple(str(form) for form in forms if form and str(form).strip())


def _answer_passes(message: Message, forms: Sequence[str], brief: briefs.Brief) -> bool:
    """Whether the entry's stored answer passes today's `check_pair`, judged form by form (#565).

    "Settled" after #565 means *translated and passing*: an entry whose stored form a later rule change
    refuses is not settled work, and the gap it left was measured — 19 `zh-Hans` answers the quote rule
    refused sat in the catalog through two later runs. English and stored forms pair by index — a
    one-form locale asks the singular only, and the entry it wrote carries one stored form to match —
    and a pair of different lengths is a malformed entry, which fails like any other.
    """
    sources = tuple(str(form) for form in forms)
    stored = _stored_forms(message)
    if len(stored) != len(sources):
        return False
    if plural_mismatch(sources, stored):
        return False
    key = str(sources[0])
    return all(
        not check_pair(source, target, brief, msgid=key).reasons
        for source, target in zip(sources, stored, strict=True)
    )


def flag_stale_answers(catalog: Catalog, *, brief: briefs.Brief,
                       only: str | Sequence[str] | None) -> int:
    """Flag the settled entries today's checks refuse, and return how many were flagged (#565).

    The other half of the provenance rule. An entry this tool did not write is a person's, and a run
    never replaces it — but a rule change can make its answer stale, and a stale answer that keeps
    reading as settled work is the gap #565 measured. The flag is what surfaces it: the entry stops
    counting as settled, to a person and to the next run, and its text stays for someone to fix by
    hand. Blank, already-fuzzy and marked entries are not the scan's: the marked ones are the run's to
    re-ask, and a blank entry has no stale answer to flag.

    ``only`` narrows the scan the way it narrows the ask, so a refusal list can be walked in one pass.
    """
    needles = tuple(one.lower() for one in ((only,) if isinstance(only, str) else only or ()))
    forms_of = catalog.num_plurals
    flagged = 0
    for message in catalog:
        if not message.id:
            continue
        raw = message.id
        forms: tuple[str, ...] = tuple(
            str(part) for part in (raw if isinstance(raw, tuple) else (raw,))
        )
        if forms_of == 1:
            forms = forms[:1]
        key = forms[0]
        if needles and not any(one in key.lower() for one in needles):
            continue
        if _is_tool_authored(message) or message.fuzzy or not _written(message):
            continue
        if _answer_passes(message, forms, brief):
            continue
        message.flags.add("fuzzy")
        flagged += 1
    return flagged


def units_to_author(
    catalog: Catalog, *, brief: briefs.Brief, reauthor: bool, only: str | Sequence[str] | None
) -> list[Unit]:
    """Every entry this run is to author, chosen by provenance (#565).

    The marker says who wrote the entry and today's checks say whether the tool's own still stands:

    * **Blank** — nobody has written this entry, marked or not, and the run authors it.
    * **Fuzzy and marked** — the tool's own guess carried across moved English; re-authored.
    * **Fuzzy and unmarked** — a person's entry, and the flag is theirs to confirm. The run leaves it
      for them, which is a deliberate change from re-authoring every fuzzy entry: that overwrote a
      person's work on the strength of a flag Babel set, not a person (#565 decision 3).
    * **Settled and marked** — asked again only when today's `check_pair` refuses the stored form.
      "Settled" means *translated and passing* (#565 decision 1). A marked entry that still passes is
      left alone.
    * **Settled and unmarked** — a person's finished work, never asked for. :func:`flag_stale_answers`
      flags the stale ones; the text stays theirs to fix.

    ``reauthor`` is the flavour pass (#388), and it re-authors the marked entries and only those: a
    person's entry — the hand-written landing page copy among them — survives the pass untouched and
    unmarked, because overwriting it would stamp the tool's marker on a sentence a person wrote and
    mis-record provenance in the one file that carries it.

    ``brief`` is the style brief whose checks judge a stored answer; it is required because "still
    passing" is only meaningful against a particular judge.

    ``only`` narrows the run to ids containing the text, and takes a list as well as one string: a check
    that named the entries it refused can hand them straight back in one pass. Matching one id per pass
    was the alternative, and 51 passes over a catalog that merges and re-reads itself each time is not a
    way to get anything done.
    """
    needles = tuple(one.lower() for one in ((only,) if isinstance(only, str) else only or ()))
    units: list[Unit] = []
    # A one-form locale asks the singular English only (#533's decision 1). Asking both forms of
    # `%(count)s model` / `%(count)s models` to a language with one plural form invites two answers that
    # are the same sentence, and the check that refuses "both forms came back identical" (`plural_mismatch`)
    # is a two-form rule: it exists to stop Pirate printing `1 models` for a count of one, and it has no
    # meaning where there is only one form to print. The count still reaches the page — `%(count)s` is in
    # the one string — it just does not change which string.
    forms_of = catalog.num_plurals
    for message in catalog:
        if not message.id:
            continue
        # Babel types a message id as `str | tuple[str, ...] | list[str]`; a catalog key is really a
        # string or a two-form tuple, so narrow once here and every use below reads clean.
        raw = message.id
        if isinstance(raw, tuple):
            msgid: str | tuple[str, str] = (str(raw[0]), str(raw[1]))
        else:
            msgid = str(raw)
        forms: tuple[str, ...] = (msgid,) if isinstance(msgid, str) else msgid
        if forms_of == 1 and len(forms) > 1:
            forms = forms[:1]
        key = forms[0]
        if needles and not any(one in key.lower() for one in needles):
            continue
        if reauthor:
            # The flavour pass re-authors what the tool wrote, and only that (#565): an unmarked entry
            # is a person's, settled or blank, and the pass leaves it alone.
            if _is_tool_authored(message):
                units.append(Unit(msgid=msgid, forms=forms))
            continue
        marked = _is_tool_authored(message)
        if not _written(message):
            # Blank: nobody has written this entry, marked or not, and the run authors it.
            units.append(Unit(msgid=msgid, forms=forms))
        elif message.fuzzy and marked:
            # The tool's own fuzzy guess about moved English: re-author it.
            units.append(Unit(msgid=msgid, forms=forms))
        elif marked and not _answer_passes(message, forms, brief):
            # The tool's own settled entry, and today's checks refuse the stored form: ask again.
            units.append(Unit(msgid=msgid, forms=forms))
        # Everything else is a person's: settled and passing, settled and stale (the scan flags it),
        # or fuzzy (Babel's or the scan's note). Theirs to confirm, not ours to overwrite.
    return units


def _tsv(text: str) -> str:
    """One field for the report table: no tab, no newline, so a row stays one row.

    A model answer *can* come back over several lines — that is one of the shapes `parse_answer` has to
    untangle — and a candidate is written into the table verbatim, so the field is flattened rather than
    the row risked. The catalog is not affected: only the report table passes through here.
    """
    return " ".join(text.split())


@dataclass(frozen=True)
class Refusal:
    """One entry a run refused: its id, why, and what the model actually wrote (#562).

    The third field is the reason this ticket exists. A reason alone says "the guide rules a different
    word for what this line says: 均值 (say 平均)" without saying whether the model wrote 均值 or wrote
    平均值 and was caught by a substring — and #558's fix turned on that difference, so answering it took
    a probe that spent model calls to reconstruct one string. Keeping the candidate costs nothing the
    run did not already have in hand.

    Empty ``tried`` is a real state, not a missing one: it means the endpoint never answered (a 503 from
    a loaded router, a timeout), so there is no text to quote and none is invented.
    """

    msgid: str
    reasons: tuple[str, ...]
    tried: tuple[str, ...] = ()

    def describe(self) -> str:
        """The log line for this refusal: the id, the reasons, then each rejected candidate."""
        head = f"  refused  {self.msgid[:70]!r}: {'; '.join(self.reasons)}"
        if not self.tried:
            return head + "\n         wrote  (nothing: the endpoint did not answer)"
        return head + "\n" + "\n".join(f"         wrote  {one!r}" for one in self.tried)


@dataclass
class Report:
    """What one run did, and everything it refused."""

    locale: str
    model: str
    total: int
    settled: int
    from_cache: int = 0
    # Answers that came from `docs/terminology.md` rather than from the endpoint: ids the guide rules
    # word for word. Counted apart because a reader comparing two runs needs to know that a rising
    # translated count is not always the model doing more work.
    from_guide: int = 0
    # Settled entries the stale scan flagged for a person (#565): unmarked, and today's checks refuse
    # their stored answer. Counted apart from `settled` because a flagged entry is no longer settled
    # work, and apart from `refused` because nothing was asked of the endpoint about them.
    flagged: int = 0
    translated: int = 0
    refused: list[Refusal] = field(default_factory=list)
    # The second model's name, or empty when this run had none (#647). Counted and printed apart from
    # `calls` because two models reading the same corpus are two costs, and a reader watching a loaded
    # router has to be able to tell which one is busy.
    verifier: str = ""
    verified: int = 0
    overruled: int = 0
    verifier_calls: int = 0
    # Entries this run rewrote **shorter** than they were (#647). Allowed, and counted: the tool may
    # re-word the sentences it marked as its own, and a flavour pass that comes back with two clauses
    # where there were four is the rewrite it was asked for. What is not allowed is doing that to a
    # sentence nobody marked, which is why the count exists — a run whose `loss` line is long is a run
    # whose brief needs reading, and the number is the only place that shows it.
    shrank: int = 0
    # Completions the run actually asked for, retries included, not the number of batches: a batch that
    # needed two goes is two calls to the endpoint, and that is the number a loaded fleet is measured on.
    calls: int = 0
    # Wall clock of the run, set by :func:`author_catalog` before it returns. `calls` alone cannot answer
    # "how long did that take", and the gap between the two is the interesting part: a cold pass moves
    # fast, while a warm pass over the same handful of refusals can spend most of its minutes queued
    # behind the traffic it is itself putting on a loaded router.
    elapsed_s: float = 0.0
    # `(english, translation)` for what this run wrote, so a run can be read before it is committed.
    # Capped: the point is a feel for the register on a `--dry-run`, not a copy of the catalog, which
    # the diff already shows.
    preview: list[tuple[str, str]] = field(default_factory=list)

    PREVIEW_LINES = 12

    def _clock(self) -> str:
        """Wall clock, and what the run authored per minute of it.

        Reported apart from ``calls`` because the two separate sharply. A cold pass over the corpus is
        ~80 calls and moves along; a warm pass over 24 refusals asks less and can still take longer,
        because most of its minutes go to waiting in a loaded router's queue behind the traffic the run
        itself is offering. Throughput counts **entries this run authored**, not lines — a plural pair
        is one entry asked as two lines — and leaves out cache hits, which are arithmetic rather than
        endpoint work, so the figure is time the model actually spent.
        """
        whole = round(self.elapsed_s)  # `round` of a float is already an int
        clock = f"{whole} s" if whole < 60 else f"{whole // 60} m {whole % 60:02d} s"
        if self.elapsed_s <= 0 or not self.translated:
            return f"wall clock {clock}; nothing new was authored, so the time went on asking"
        return f"wall clock {clock}; {self.translated} authored at {self.translated * 60 / self.elapsed_s:.1f}/min of model time"

    def show(self) -> None:
        # `total` counts every id; `settled`, `from_guide`, `from_cache`, `translated` and `flagged`
        # are what this run did *not* have to author. What is left over was neither: the model refused
        # it and the entry kept the text it already had. Coverage cannot see that — a catalog carrying
        # an older run's translation still reports 100 % — so the run's own summary says it, and a
        # refused entry is never a silent pass. The flagged clause is #565's: a person's stale answer
        # the scan surfaced rather than replaced.
        ruled = f", {self.from_guide} from docs/terminology.md" if self.from_guide else ""
        flagged = f", {self.flagged} flagged stale for a person to fix" if self.flagged else ""
        # #647's line, and it is printed whether or not a person confirmed the re-authoring: the reader
        # who passed --allow-loss is exactly the reader who wants to know what it took.
        loss = (f", {self.shrank} entr{'y' if self.shrank == 1 else 'ies'} lost translation"
                if self.shrank else "")
        carried = (self.total - self.settled - self.from_guide - self.from_cache
                   - self.translated - self.flagged)
        print(
            f"{self.locale}: {self.total} ids, {self.settled} settled and left alone{ruled}, "
            f"{self.from_cache} from the cache, {self.translated} translated in {self.calls} call(s)"
            + flagged
            + loss
            + (f", {carried} refused and kept what they had" if carried else "")
        )
        if self.verifier:
            # Two models reading one corpus are two costs, and a reader watching a loaded endpoint has
            # to be able to tell which one is busy (#647).
            print(f"        reviewed by {self.verifier}: {self.verified} answers read, "
                  f"{self.overruled} overruled, {self.verifier_calls} call(s)")
        print(f"        {self._clock()}")
        for english, translated in self.preview:
            print(f"     {english[:48]!r} → {translated[:90]!r}")
        for refusal in self.refused:
            print(refusal.describe(), file=sys.stderr)


def _ruled_answer(
    unit: Unit, brief: briefs.Brief, guide: terminology.Guide | None
) -> list[str] | None:
    """The answer `docs/terminology.md` already gives for this id, or ``None`` if it gives none.

    A *Ruled entries* row is a person's ruling about one message id's whole wording, and `check_pair`
    already refuses every other answer to that id. So for those ids the ask is a coin-toss against a
    ruling the model is told about and still misses: `ready` → 就绪 was refused on every one of the first
    four `zh-Hans` runs — the model answered 已就绪 or 可用 — and each refusal left the entry blank on a
    page whose wording was settled months ago (#558). Writing the ruling is arithmetic over a decision a
    human made, and it is what the guard over the guide's own rows (`tests/test_terminology.py`) already
    checks pair by pair.

    Two things keep this narrow. Only a single-form id is answered this way: a plural site has more than
    one English side and one target, and which form a one-form locale answers is `sync`'s question, not a
    row's. And the ruling is still put through `check_pair` before it is written — a ruling the judge
    would refuse falls back to asking, so a contradiction in the table shows up as a refusal a person has
    to read, rather than as a catalog that quietly carries a row no answer could pass.
    """
    if guide is None or not isinstance(unit.msgid, str):
        return None
    source = unit.msgid
    row = guide.entry(source)
    if row is None:
        return None
    return [row.target] if check_pair(source, row.target, brief, msgid=source).ok else None


def author_catalog(
    locale: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    reauthor: bool = False,
    only: str | Sequence[str] | None = None,
    limit: int | None = None,
    batch: int = DEFAULT_BATCH,
    chars: int = BATCH_CHARS,
    timeout: float = gemma.DEFAULT_TIMEOUT_S,
    client: httpx.Client | None = None,
    write: bool = True,
    report_path: Path | None = None,
    verifier: Verifier | None = None,
    allow_loss: bool = False,
) -> Report:
    """Translate one locale's catalog, write it, and say exactly what was refused."""
    brief = briefs.brief_for(locale)
    if brief is None:
        raise AuthorError(
            f"{locale} has no style brief, so nobody has said what its copy is meant to sound like. "
            f"Write one in scripts/locale/briefs.py, or translate the catalog by hand: a model with no "
            f"brief invents a register, which is worse than English."
        )
    if verifier is not None and verifier.model == model:
        raise AuthorError(
            f"the reviewer is {model!r}, the model that is writing: an adversarial loop between one "
            "model and itself checks whether it agrees with itself, which is not an argument. Name a "
            "different one with --verify-model, or drop the flag and run without a reviewer."
        )
    catalog = _merged(locale, extract_mod.extract(), brief)
    # #565's stale scan runs before the ask, and not under `--reauthor`: a flavour pass re-authors what
    # the tool wrote, and the scan's flags are the normal run's rhythm of care for a person's entries.
    flagged = 0 if reauthor else flag_stale_answers(catalog, brief=brief, only=only)
    if flagged:
        print(f"scan    {flagged} settled entr{'y' if flagged == 1 else 'ies'} a person wrote "
              "that today's checks refuse; flagged fuzzy, text left for them")
    units = units_to_author(catalog, brief=brief, reauthor=reauthor, only=only)
    total = len([message for message in catalog if message.id])
    if limit is not None:
        units = units[:limit]
    # Ids the guide already answers are settled before the ask, so they never reach a batch.
    guide = terminology.guide_for(brief.terminology_locale) if brief.terminology_locale else None
    ruled: list[tuple[Unit, list[str]]] = []
    asked: list[Unit] = []
    for unit in units:
        answer = _ruled_answer(unit, brief, guide)
        if answer is None:
            asked.append(unit)
        else:
            ruled.append((unit, answer))
    units = asked
    started = time.monotonic()
    report = Report(
        locale=locale, model=model, total=total,
        settled=total - len(units) - len(ruled) - flagged, refused=[], flagged=flagged,
    )
    for unit, answer in ruled:
        # A ruling is a person's wording the tool transcribes, so it carries no marker (#565).
        if _write_entry(catalog, unit, answer, report=report, mark_authored=False,
                        allow_loss=allow_loss):
            report.from_guide += 1
            if len(report.preview) < Report.PREVIEW_LINES:
                report.preview.append((unit.forms[0], answer[0]))

    # A reviewer changes what the cache may be used for, not merely what a run costs: an answer it has
    # never read is not a vetted answer, so a run that is running with one starts from nothing for those
    # entries rather than writing text nobody outside the author has looked at.
    cache = load_cache(locale, model=model, brief=brief,
                       verified_by=verifier.model if verifier else None)
    todo: list[Unit] = []
    for unit in units:
        cached = cache.get(unit.key)
        cached_out = cached.get("out") if isinstance(cached, dict) else None
        if (
            isinstance(cached_out, list)
            and cached.get("src") == list(unit.forms)
            and all(isinstance(one, str) and one.strip() for one in cached_out)
        ):
            if _write_entry(catalog, unit, [str(one) for one in cached_out],
                            report=report, allow_loss=allow_loss):
                report.from_cache += 1
        else:
            todo.append(unit)

    unit_by_key = {unit.key: unit for unit in todo}
    # The report is opened before the first call, so an interrupted run leaves the half it got written
    # rather than nothing — the same reason the cache exists.
    report_file = None
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_file = report_path.open("w", encoding="utf-8")
        report_file.write("english\ttranslation\trefused_wrote\trefused_why\n")
    try:
        for lines in pack(todo, count=batch, chars=chars):
            accepted, reasons, tried, asked = author_lines(
                lines, brief=brief, base_url=base_url, api_key=api_key, model=model,
                timeout=timeout, client=client, verifier=verifier,
            )
            report.calls += asked
            by_unit: dict[str, list[tuple[int, Line, str | None]]] = {}
            for index, (line, text) in enumerate(zip(lines, accepted, strict=True)):
                by_unit.setdefault(line.unit, []).append((index, line, text))
                if report_file is not None:
                    # Four columns, because a run that only lists what it wrote cannot be read for what
                    # it refused: the candidate and the reason are the two things that make a refusal
                    # reviewable without spending model calls to reconstruct it (#562).
                    report_file.write("\t".join((
                        _tsv(line.raw), _tsv(text or ""),
                        _tsv("" if text is not None else (tried[index] or "")),
                        _tsv("" if text is not None else "; ".join(reasons[index])),
                    )) + "\n")
            for key, triples in by_unit.items():
                unit = unit_by_key[key]
                forms = [text for _index, _line, text in triples]
                if len(forms) == len(unit.forms) and all(form and form.strip() for form in forms):
                    written = [str(form) for form in forms]
                    if _write_entry(catalog, unit, written, report=report, allow_loss=allow_loss):
                        # `verified` records who read what is being written, so the next run can tell a
                        # vetted cache entry from one the reviewer never saw (#647). None is honest
                        # about there being no reviewer, and a run that adds one re-asks these.
                        cache[unit.key] = {
                            "src": list(unit.forms), "out": written,
                            "verified": verifier.model if verifier else None,
                        }
                        report.translated += 1
                        if len(report.preview) < Report.PREVIEW_LINES:
                            report.preview.append((unit.forms[0], written[0]))
                    # else: every check passed and the entry still may not change, because the shorter
                    # answer belongs to somebody else's sentence. It is not cached either: the cache
                    # holds what this run shipped, and caching what it refused would make a later run
                    # apply an answer the run that made it would have refused.
                else:
                    why = tuple(
                        reason
                        for index, _line, text in triples
                        if text is None
                        for reason in reasons[index]
                    )
                    said = tuple(
                        one
                        for index, _line, text in triples
                        if text is None
                        for one in ((tried[index],) if tried[index] else ())
                    )
                    report.refused.append(Refusal(key, why or ("no answer passed the checks",), said))
                    # #565 decision 2: a refusal repairs with fuzzy, not replacement. The entry keeps
                    # the text it already had, and the flag goes on so the form stops reading as settled
                    # work — to a person and to the next run. A blank entry stays blank: there is no
                    # stored text to keep and no settled claim to flag.
                    stored = catalog.get(unit.msgid)
                    if stored is not None and _written(stored):
                        stored.flags.add("fuzzy")
            if report_file is not None:
                report_file.flush()
            if write:
                # Saved after every batch, not only at the end. A run of ~70 calls over a live endpoint
                # *will* be interrupted — that is what the cache is for — and a cache written once at the
                # finish line caches nothing that a killed run did.
                save_cache(locale, cache, model=model, brief=brief)
    finally:
        if report_file is not None:
            report_file.close()

    report.verified = verifier.checked if verifier else 0
    report.overruled = verifier.overruled if verifier else 0
    report.verifier_calls = verifier.calls if verifier else 0
    report.verifier = verifier.model if verifier else ""

    if write:
        path = i18n.catalog_path(locale)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A locale this run authored has nothing awaiting anyone's confirmation, and a fuzzy header on a
        # catalog that reports 100 % is the combination `msgfmt` complains about (#353).
        catalog.fuzzy = False
        # Babel writes `POT-Creation-Date` from this, and `catalog.update(template)` above copied the
        # extracted template's clock into it (#794). Re-pin it to `sync`'s constant: the documented
        # rebase recipe is `sync` then `author`, so if the last writer stamps the wall clock then every
        # branch that follows the recipe pushes a clock — which is how #758 and #759 were refused on
        # review three times over one header line. Order should not matter between two commands
        # that write one file.
        catalog.creation_date = CATALOG_CREATION_DATE
        with path.open("wb") as handle:
            write_po(handle, catalog, width=78)
        save_cache(locale, cache, model=model, brief=brief)
    # Set last on purpose: the catalog write and the cache save are part of what a run costs, and the
    # figure a reader compares against "how long did that take" is the whole of it.
    report.elapsed_s = time.monotonic() - started
    return report


def _write_entry(
    catalog: Catalog,
    unit: Unit,
    forms: Sequence[str],
    *,
    report: Report,
    mark_authored: bool = True,
    allow_loss: bool = False,
) -> bool:
    """Write one entry, unless writing it would take translation away from a sentence that is not the tool's.

    The rule is `sync.shortened` — the one the merge refuses a whole run on — imported rather than
    re-derived, because #647's ruling names the two tools answering "is this run taking translation
    away?" differently as the thing to prevent. What each of them *does* about a loss differs, and the
    reason is provenance (#565), not a second rule:

    * an entry carrying :data:`AUTHOR_MARKER` is this tool's own sentence, and re-wording it is the job.
      The loss is counted, printed, and stands;
    * an entry without the mark is somebody's. The candidate is refused like any other failed answer,
      the stored text is left exactly as it was, and the run exits non-zero. `--allow-loss` is what a
      person says once they have read the entry and decided the shorter answer is the point; the count
      prints either way, because the reader who confirmed a re-authoring is the reader who wants to
      know what it cost.

    The ruled answers from `docs/terminology.md` fall in the second class on purpose: they are written
    unmarked, because a ruling is a person's wording that the tool transcribes. A guide row that would
    shorten a shipped sentence is a contradiction between the guide and the catalog for a person to
    read, not something to write quietly.

    Returns whether the entry was written, so each caller keeps its own counter honest.
    """
    stored = catalog.get(unit.msgid)
    if stored is not None:
        was = forms_of(stored)
        # Different form counts are a shape change, not a shrink: a catalog moving to or from a
        # one-form locale (#539) rewrites every plural entry without taking anything from it.
        if len(was) == len(forms) and (detail := shortened(was, forms)) is not None:
            if allow_loss or _is_tool_authored(stored):
                report.shrank += 1
                print(f"loss    {unit.forms[0][:70]!r}: {detail}"
                      + ("" if allow_loss else " — this tool wrote it, so a rewrite may shorten it"))
                _apply(catalog, unit, forms, mark_authored=mark_authored)
                return True
            report.refused.append(Refusal(
                unit.key,
                (f"the rewrite takes translation away ({detail}) and this entry is not the tool's to "
                 "re-word; its own text was left in place — pass --allow-loss if the shorter answer "
                 "is the point",),
                tuple(forms),
            ))
            return False
    _apply(catalog, unit, forms, mark_authored=mark_authored)
    return True


def _apply(catalog: Catalog, unit: Unit, forms: Sequence[str], *,
           mark_authored: bool = True) -> None:
    """Write one entry's forms into the catalog, and stop it claiming to await a person's confirmation.

    ``mark_authored`` stamps :data:`AUTHOR_MARKER` on what was written (#565): the marker is how the
    next run tells the tool's own entry from a person's, and an entry the tool wrote without the mark
    would be read as a person's and left stale. The ruled path passes False — a *Ruled entries* row is
    a person's ruling in `docs/terminology.md` that the tool transcribes, not authors, and claiming it
    would mis-record provenance in the one file that carries it.
    """
    message: Message | None = catalog.get(unit.msgid)
    if message is None:
        raise AuthorError(f"{unit.msgid!r} vanished from the catalog mid-run")
    message.flags.discard("fuzzy")
    # A plural site always gets a **tuple**, even when the locale has one form (#539). Babel's writer
    # iterates `message.string` when the id is a plural pair, so handing it a bare string writes the first
    # *character* as `msgstr[0]` — a one-form locale would ship `个` where the answer was 个模型. A
    # singular id is the only place a plain string is right.
    message.string = tuple(forms) if isinstance(unit.msgid, tuple) else forms[0]
    if mark_authored:
        _stamp_author(message)


def _merged(locale: str, pot: Catalog, brief: briefs.Brief) -> Catalog:
    """This locale's catalog, with the freshly extracted pot merged into it.

    `sync._load_or_create` does the same merge. It is not shared so the author can run against a locale
    `sync` has never created — which is the state a new language is in the moment its brief is written.
    `Catalog.update` inserts a message the catalog has never seen **by reference**, which is precisely
    how Pirate once ended up holding another locale's strings (#353), so the template is copied first.
    """
    template = Catalog(project=pot.project, version=pot.version,
                       msgid_bugs_address=pot.msgid_bugs_address)
    for message in pot:
        if message.id:
            template[message.id] = message.clone()
    path = i18n.catalog_path(locale)
    if path.exists():
        with path.open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
    else:
        catalog = Catalog(locale=i18n.babel_tag(locale), project=pot.project, version=pot.version,
                          msgid_bugs_address=pot.msgid_bugs_address)
    # Owned by the brief on every run, not only at creation: the header is where the file says who
    # authors it, and a header pointing at a generator that no longer exists is a licence to hand-edit
    # something the next run will overwrite.
    catalog.header_comment = brief.header_comment
    catalog.update(template)
    return catalog


# --- the command ----------------------------------------------------------------------------------

def _setting(*names: str) -> str | None:
    """The first of these environment variables that is set.

    `DOCWRITER_*` is read as the fallback because that is the endpoint this tool is asked to use — the
    same Gemma the copy pass goes to, with the same key — so an operator who configured one should not
    have to configure the second. `LOCALE_AUTHOR_*` wins, so a translation run can be aimed at a
    different model without moving the copy pass.
    """
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.locale.author",
        description="Author a locale's catalog with a Gemma, and check every answer (#498).",
    )
    parser.add_argument("--locale", default=i18n.PSEUDO_LOCALE, help="the locale to author (default: pir)")
    parser.add_argument("--model", default=_setting("LOCALE_AUTHOR_MODEL", "DOCWRITER_MODEL")
                        or gemma.DEFAULT_MODEL,
                        help="'auto' picks this endpoint's Gemma, as the docwriter does")
    parser.add_argument("--base-url",
                        default=gemma.configured_base_url(("LOCALE_AUTHOR_BASE_URL",)),
                        help="the OpenAI-compatible endpoint to ask (or LOCALE_AUTHOR_BASE_URL / "
                             "DOCWRITER_BASE_URL / BUNCHA_AI_BASE_URL)")
    parser.add_argument("--api-key", default=_setting("LOCALE_AUTHOR_API_KEY", "DOCWRITER_API_KEY"),
                        help="a client key for the proxy surface, never an admin token")
    parser.add_argument("--key-file", default=_setting("LOCALE_AUTHOR_KEY_FILE", "DOCWRITER_KEY_FILE"),
                        help="read the key from this file instead of the environment")
    parser.add_argument("--timeout", type=float,
                        default=float(_setting("LOCALE_AUTHOR_TIMEOUT") or gemma.DEFAULT_TIMEOUT_S),
                        help="keep this above the endpoint's queue_wait_timeout_s (600 s default)")
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="entries per call")
    parser.add_argument("--only", action="append", default=None, metavar="TEXT",
                        help="author only entries whose id contains this text; repeat the flag for more")
    parser.add_argument("--limit", type=int, default=None, help="author at most this many entries")
    parser.add_argument("--reauthor", action="store_true",
                        help="re-author every entry this tool authored, not only the stale ones "
                             "(#565: an entry without the author marker is a person's, and is left alone)")
    parser.add_argument("--verify-model", default=_setting("LOCALE_AUTHOR_VERIFY_MODEL"),
                        metavar="MODEL",
                        help="a second model that reads every answer the checks accepted and "
                             "refuses the ones whose meaning drifted (#647). Must not be the writing "
                             "model: one model checking its own output is not an argument. 'auto' "
                             "resolves against --verify-base-url, so pointing it at the same endpoint "
                             "as the author is a refusal, not a shorter path")
    parser.add_argument("--verify-base-url",
                        default=_setting("LOCALE_AUTHOR_VERIFY_BASE_URL"),
                        help="the endpoint for --verify-model (default: the author's)")
    parser.add_argument("--allow-loss", action="store_true",
                        help="let a rewrite shorten an entry this tool did not author; without it such "
                             "an answer is refused and the entry keeps its text (#647)")
    parser.add_argument("--dry-run", action="store_true",
                        help="translate and report, but write neither catalog nor cache")
    parser.add_argument("--report", default=None, metavar="PATH",
                        help="also write an english/translation/refused table here, for reading the run over")
    args = parser.parse_args(argv)

    if not args.base_url:
        parser.error(gemma.missing_base_url_message(("LOCALE_AUTHOR_BASE_URL",)))
    api_key = args.api_key
    if not api_key and args.key_file:
        try:
            api_key = Path(args.key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            parser.error(f"--key-file {args.key_file}: {exc}")
    if not api_key:
        parser.error(
            "no client key: pass --api-key or --key-file, or set LOCALE_AUTHOR_API_KEY "
            "(DOCWRITER_API_KEY is read too)"
        )

    try:
        model = gemma.resolve_model(args.base_url, api_key, args.model, args.timeout)
    except gemma.RewriteError as exc:
        print(f"author: {exc}", file=sys.stderr)
        return 1
    print(f"author  {args.locale} from {gemma.api_origin(args.base_url)} using {model}")
    print(f"        {args.batch} entries per call, timeout {args.timeout:g}s, "
          f"{'no write' if args.dry_run else 'writing the catalog'}")

    verifier = None
    if args.verify_model:
        verify_base = args.verify_base_url or args.base_url
        verify_key = _setting("LOCALE_AUTHOR_VERIFY_API_KEY") or api_key
        try:
            verify_model = gemma.resolve_model(verify_base, verify_key, args.verify_model, args.timeout)
        except gemma.RewriteError as exc:
            print(f"author: {exc}", file=sys.stderr)
            return 1
        verifier = Verifier(base_url=verify_base, api_key=verify_key, model=verify_model,
                            timeout=args.timeout)
        print(f"        reviewed by {verify_model} from {gemma.api_origin(verify_base)}, "
              "which did not write any of it")

    try:
        report = author_catalog(
            args.locale,
            base_url=args.base_url,
            api_key=api_key,
            model=model,
            reauthor=args.reauthor,
            only=args.only,
            limit=args.limit,
            batch=args.batch,
            timeout=args.timeout,
            write=not args.dry_run,
            report_path=Path(args.report) if args.report else None,
            verifier=verifier,
            allow_loss=args.allow_loss,
        )
    except AuthorError as exc:
        print(f"author: {exc}", file=sys.stderr)
        return 1
    report.show()
    i18n.reset_catalog_cache()
    coverage = i18n.coverage(args.locale)
    print(f"        {coverage.translated}/{coverage.total} ({coverage.percent:.0f} % translated)")
    return 1 if report.refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
