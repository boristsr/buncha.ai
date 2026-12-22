"""The per-page locale guard (#546): a page may show its own language, or a gap it declares.

Coverage over a catalog cannot say whether a *page* is translated. `scripts/locale` counts the ids
extraction found, so a locale can report 100 % while a page still renders English — because the English
on that page was never an id. #543 measured the residue on this build: the Settings page's 115 setting
labels and 9,285 words of help prose live in Python dictionaries, 91 flash strings live in route
handlers, and 38 tooltips sit in bare `title="…"` attributes. No catalog can reach any of it, and no
coverage report will ever mention it. #388 was the same shape at smaller scale: twelve entries inside a
catalog that said 100 %.

So this module judges a **rendered page**, under a locale whose answers are written in a non-Latin
script, and asks one question of every run of Latin prose a reader can see: is it something the locale is
allowed to write, or is it English the page never offered to translation? The first answer comes from
`docs/terminology.md` (the guide's *Kept Latin* words and its *Kept shapes* rules) plus the values the
router itself prints; the second is only acceptable under a **declared gap** for this page — a copy
region named by where it sits in the markup, with a ceiling on how many Latin words it may hold and a
reason naming the ticket that decided it.

Five lists, deliberately not merged, because #544's follow-up (comment 15751) rules them different
kinds of statement:

* the guide's *Kept Latin* words and a brief's `keep_terms` — a statement about a **word** ("this is a
  proper noun in any language"), ruled once for the whole language;
* the guide's *Kept shapes* — a statement about **how a string is written**: a quoted literal, a settings
  key, a figure. #353 ruled them in prose ("never translate a backquoted literal, a refusal code, a model
  id or a credential"); this module implements each name and `tests/test_terminology.py` refuses the two
  to drift;
* the values the router and its APIs print — enum values, model ids, credentials, locale tags and
  language names: the strings a reader sees in a JSON response and searches the docs for;
* a brief's `name_ids` — ids whose correct answer *is* the English string, which is an authoring rule and
  nothing to do with a page;
* this file's **declarations** — a statement about the **catalog** ("this copy has no id yet"), which is a
  fact about the build's progress, shrinks as #543's commits land, and is reviewed one region at a time.

Merging the last of those into the first would let a missing translation hide behind "this is a proper
noun", which is the lie #388 was filed for. So a declaration is a ceiling, not a licence: more Latin than
declared is refused (new unwrapped copy is caught even inside a region somebody already gave up on), and a
declaration whose copy is gone is refused as a stale claim.

A gap is declared **to the reader as well as to the guard**: a page that declares a gap must render the
notice (`page_gaps.NOTICE_CONTEXT`), so nobody hunts for Chinese wording that does not exist. The Settings
page is where that matters most: its gap is thousands of words, and a reader who cannot find a word in the
catalog has to be told why.

The judged set is every page a request can answer: an index, a detail page addressed by a row's id, and the
pages a stranger sees, because `/` renders different copy to someone who has not signed in than to an
operator. `tests/test_page_locale_gaps.py` reads that list out of the route source, so a new template cannot
join the build without being judged and declaring its own English.

Why a fixture locale: Pirate answers in Latin, so it cannot show a gap — every word on a Pirate page is
Latin and the question has no meaning. The discriminator is therefore the **answer script**, the same one
#533's decision 2 uses for the sprinkled-English refusal: `uses_non_latin_answers()` says whether a
locale's catalog is one the guard can ask this question about. The guard runs against a catalog whose
answers are Han (`tests/test_page_locale_gaps.py` builds one over the real English corpus and renders the
real pages), and a real language joins that same check the day it has a catalog, with no change to this
file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from buncha_ai import i18n
from buncha_ai.locale_gaps import (
    NOTICE_CLASS,
    PRINTED_VALUES,
    Gap,
    covers,
    enum_values,
    gaps_for,
)

# Never prose the reader reads: markup a browser consumes rather than a page shows.
SKIP_TAGS = frozenset({"script", "style", "head", "noscript", "template"})
# Attributes whose value is shown to the reader. #543's inventory counts 38 bare `title="…"` attributes as
# untranslated copy, and the tooltip affordance (#219) carries its prose in `data-tip`, so both are read:
# a tooltip reachable only on hover is still copy the page is showing. `alt` and `aria-label` are the same
# copy reached by a screen reader instead of a mouse. A `placeholder` is *not* read: it is an example of
# what to type (`sk-lr-…`, `qwen`, a slug), and #533's rule is that a string the reader must reproduce
# stays Latin — reading placeholders as copy would declare half the form fields as translation gaps
# without adding one translated word.
TEXT_ATTRS = ("title", "data-tip", "alt", "aria-label")
# Elements that cannot nest, so the scanner must not hold them open.
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
})
# The *Kept shapes* name `code element`: copy the router is *quoting* rather than saying. The guide rules
# a backquoted literal, a refusal code, a model id and a credential verbatim; the markup says so with
# `code`/`pre`/`kbd`/`samp`/`var`/`output`, and reading those is the same rule with the tags doing the
# saying.
LITERAL_TAGS = frozenset({"code", "pre", "kbd", "samp", "var", "output"})

# Where the reader is told about a gap. `base.html` writes this class, the guard requires it on any page that
# declares one, and `tests/test_page_locale_gaps.py` pins the sentence inside it as a catalog id. The class is
# imported from the product (`buncha_ai.locale_gaps.NOTICE_CLASS`) so the page and the guard name the same
# element.
NOTICE_CONTEXT = f"p.{NOTICE_CLASS}"

# The *Kept shapes* table in `docs/terminology.md`, implemented as patterns on the text. A name in that
# table with no rule here — or a rule here for a name the table does not rule — is a drift
# `tests/test_terminology.py` refuses, because the guide is the document that decided it and this module is
# only the enforcement.
SHAPE_PATTERNS: dict[str, re.Pattern[str]] = {
    # A backquoted span in copy: the string the router prints or accepts. Translating it makes an
    # instruction the reader cannot follow.
    "quoted literal": re.compile(r"`[^`]*`"),
    # A settings key, an env var, a refusal code: the reader types it into a config file or searches the
    # docs for it, and `queue_full` in a Chinese page is still `queue_full`.
    "key, env name or code": re.compile(r"\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b"),
    # A header as the wire spells it (`X-Forwarded-For`, `Content-Type`): a translation would not match what
    # the reader pastes. The two spellings are separate on purpose: the HTTP convention capitalises every
    # component (`Content-Type`), and the `X-` prefix allows whatever follows it (`X-Forwarded-For`,
    # `X-API-Key`). Reading the rule as "any capitalised hyphenated word" would exempt the Settings page's
    # `Warm-handoff` heading, which is copy the page has to translate or declare like everything else.
    "protocol or header name": re.compile(r"\b[A-Z][a-z]+(?:-[A-Z][a-z]+)+\b|\bX-[A-Za-z]+(?:-[A-Za-z]+)*\b"),
    # A figure with its unit on it — glued (`512MB`) or spaced (`24 h`, `120 ms`) — an ISO instant, an
    # address or a range. #112 and #40 keep number and date formatting out of localisation, so a figure is
    # Latin in every locale by rule, and half-translating one (`24 小时`) is worse than leaving it. The instant
    # alternative comes first: alternation is tried in order at each position, so `2026` in
    # `2026-12-01T07:46:02Z` would otherwise match as a bare figure and leave `T07` behind as a stray word.
    "figure or instant": re.compile(
        # A timestamp and the `UTC` its rendering carries. The instant alternative above stops at the seconds,
        # so a page printing `2026-12-01 07:46:02 UTC` would leave the suffix standing as a stray word; the
        # suffix is part of the printed figure (#40, #112), while a sentence *about* the clock — "in UTC" —
        # is the page's own prose and is not exempt. Longest first, so the suffixed form wins over the bare one.
        r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?[0-9:.+\-]*\s+UTC\b"
        r"|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}[0-9:.+\-Z]*"
        r"|\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?\b"
        # A bare host name standing in for an address (#561's question 2): `localhost` in prose is an
        # address-shaped fact, so the servers.html ids that say an engine "on your LAN or on localhost
        # is never warned about" keep the name. The license is for host names as addresses, not a general
        # permission for any Latin word: `buncha.ai` is a product name the *Kept Latin* table rules, and a
        # dotted-token shape would match it, `e.g` and numerals too — copy the tables own.
        r"|\blocalhost\b"
        r"|\d+(?:[.,]\d+)*%?(?:/\d+)?(?:\s?[A-Za-z]{1,3}(?:/[A-Za-z]{1,3})?(?![A-Za-z]))?\b"
        # A figure the page prints **through** a placeholder — `in the last %(hours)s h` renders as
        # `in the last 24 h`, which the alternative above licenses — is the same printed figure, so its unit
        # is Latin by the same rule (#558: the strict-keep check refused `h` on 17 ids whose English carries a
        # window length, while the guide's own accepted answer for the sentence of this shape keeps it). Both
        # spellings are matched: the catalog's `%(...)s`, and the single mark `author._prose_only` leaves where
        # a span was lifted. The unit stays limited to the one-to-three letters a *symbol* is, so a placeholder
        # followed by an ordinary word licenses nothing — `at least %(tokens)s tokens` still has to say 令牌.
        r"|(?:\x00|%\([A-Za-z_0-9]+\)s|\{\{[^{}]*\}\})\s?[A-Za-z]{1,3}(?![A-Za-z])"
    ),
}
# Implemented structurally rather than on text: `code element` on `LITERAL_TAGS`, and `product wordmark`
# on the brand's classes — see `WORDMARK_CLASSES`.
STRUCTURAL_SHAPES = frozenset({"code element", "product wordmark"})
# Implemented from the product's own data, because no pattern on a word can tell a ledger enum value away
# from an ordinary English word: `medium` is a priority in a table cell and an adjective in a tooltip. The
# values come from `buncha_ai.models`' enums plus `buncha_ai.locale_gaps.PRINTED_VALUES`; the language
# tags and names come from `buncha_ai.i18n`; and an operator's own name is recognised by the region it
# stands in rather than by a list of words. See `buncha_ai.locale_gaps.enum_values` and
# `language_names` below.
CALLER_SHAPES = frozenset({"value the router or the API prints", "language tag or language name",
                           "name the operator typed"})
# A copy region the reader is *shown* rather than told about: the exemption is a statement about the
# region, not the word. `medium` is a stored priority in a table cell and an adjective in a tooltip, and
# only the two differ; without the gate the value rules would swallow prose, which is #546's warning about
# a gap hiding behind a proper noun.
GATED_SHAPES = frozenset(CALLER_SHAPES)
# Where a stored value or an operator's name can stand on its own: a table cell, a header cell, a term in a
# definition list, an option's label, a badge, a muted substate.
VALUE_TAGS = frozenset({"td", "th", "dt", "dd", "option", "optgroup", "output", "datalist", "samp", "data"})
VALUE_CLASSES = frozenset({"tag", "substate", "muted", "value", "locale-current", "chip", "badge"})
# The header wordmark (#936): `a.brand` is the topbar's link to `/` carrying the product name, and
# `span.brand-tld` the stylised ".ai" inside it. The classes are the shape — the split is presentational,
# the reader is shown one word the *Kept Latin* table already rules — and the anchor is chrome: a single
# link, never a sentence, so the exemption cannot swallow prose the way an ungated value region could.
WORDMARK_CLASSES = frozenset({"brand", "brand-tld"})

ALL_SHAPES = frozenset(SHAPE_PATTERNS) | STRUCTURAL_SHAPES | CALLER_SHAPES

# The token the scanner extracts once the shapes have been taken out of the text: an ordinary Latin word.
# Which script a locale's *answers* are in is not asked here: that is `buncha_ai.i18n.answers_in_other_script`,
# and `uses_non_latin_answers` below is a thin wrapper over it so the two callers cannot drift.
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9@./+-]*[A-Za-z0-9]|[A-Za-z]")


@dataclass(frozen=True)
class Seen:
    """One Latin word a rendered page shows.

    ``shape`` or ``kept`` names the rule that permits it; `None` on both means the page's own prose.
    ``context`` is where it sits, which is what a declaration names.
    """

    word: str
    context: str
    line: int
    kept: str | None = None
    shape: str | None = None

    @property
    def exempt(self) -> bool:
        return self.kept is not None or self.shape is not None


@dataclass(frozen=True)
class Undeclared:
    """Latin copy in a region no declaration covers."""

    context: str
    words: tuple[str, ...]
    line: int

    def describe(self, page: str) -> str:
        return (f"{page}: {len(self.words)} Latin words in {self.context!r} (first at line {self.line}) "
                f"are not in the catalog and no gap declares them: {' '.join(self.words[:12])}"
                + (" …" if len(self.words) > 12 else ""))


@dataclass(frozen=True)
class PageReport:
    """What one page rendered, and every way it broke the rule.

    ``residue`` is the measurement #546 asks for: the Latin words left outside the catalog, counted per
    region, whether or not a declaration covers them.
    """

    page: str
    residue: dict[str, int] = field(default_factory=dict)
    undeclared: tuple[Undeclared, ...] = ()
    over: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    missing_notice: bool = False

    @property
    def total(self) -> int:
        return sum(self.residue.values())

    @property
    def problems(self) -> tuple[str, ...]:
        out = [one.describe(self.page) for one in self.undeclared]
        out.extend(self.over)
        out.extend(self.stale)
        if self.missing_notice:
            out.append(f"{self.page}: declares a gap but renders no {NOTICE_CONTEXT} — a gap the reader "
                       f"cannot see is a page claiming it is translated")
        return tuple(out)


def _context(tag: str, attrs: dict[str, str | None], attr: str | None) -> str:
    """Where a piece of text sits, in the words a declaration can name.

    The tag plus its first class is the handle a template author recognises (`div.stat`, `small.hint`);
    the attribute is appended for text the reader only reaches through one (`div.stat[title]`), because
    #543's residue is exactly that: prose in an attribute while the element's own text is translated.
    """
    classes = (attrs.get("class") or "").split()
    label = tag + (f".{classes[0]}" if classes else "")
    return label + (f"[{attr}]" if attr else "")


def _structural_shape(literal: bool, wordmark: bool) -> str | None:
    """The structural shape a region's text belongs to, if any (#936): `code element` for the `<code>`-like
    tags, `product wordmark` for the brand's classes. A region inside both is a code element — the brand
    never carries code, so the order only settles markup that does not exist."""
    if literal:
        return "code element"
    if wordmark:
        return "product wordmark"
    return None


def _keep_pattern(keeps: frozenset[str]) -> re.Pattern[str] | None:
    """A pattern for the guide's kept words, longest first so `buncha.ai` is one token.

    Case-insensitive because the same ruled word reaches a page in more than one spelling — `buncha.ai`
    in a heading, `buncha-ai` in an identifier someone quoted — and
    the guide rules the *word*, not one spelling of it.
    """
    phrases = sorted((one for one in keeps if one.strip()), key=len, reverse=True)
    if not phrases:
        return None
    return re.compile("|".join(re.escape(one) for one in phrases), re.IGNORECASE)


class _Scanner(HTMLParser):
    """Walk served markup and emit the words a reader can see, tagged by what permits them.

    Context = the innermost open element. Shape = inside a `code`/`pre`/`kbd` element or the brand
    wordmark (#936), a span a *Kept shapes* pattern matches, or a word the caller says is one of the
    product's own values. One stack drives both, closed by tag name: a template that forgets to close a
    `div` must not make every following element inherit that context.
    """

    def __init__(self, keeps: frozenset[str], values: dict[str, str], phrases: dict[str, str],
                 data: frozenset[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.seen: list[Seen] = []
        self._stack: list[tuple[str, dict[str, str | None]]] = []
        self._keeps = _keep_pattern(keeps)
        self._values = values
        # A product value or a language name that is more than one word (`Pirate English`,
        # `leaping-manatee`) has to be matched as a span, because the scanner pulls words out of the text
        # and would otherwise see `Pirate` alone and ask about it.
        self._phrases = {one: rule for one, rule in phrases.items() if len(one.split()) > 1}
        self._data = data

    def _states(self) -> tuple[str, bool, bool, bool, bool]:
        context, literal, skip, value_holder, wordmark = "body", False, False, False, False
        for tag, attrs in self._stack:
            classes = set((attrs.get("class") or "").split())
            context = _context(tag, attrs, None)
            literal = literal or tag in LITERAL_TAGS
            skip = skip or tag in SKIP_TAGS
            # A value region holds its descendants: `<td><strong>ready</strong></td>` is still a cell
            # printing one stored value. Inherit rather than read only the innermost tag, or the exemption
            # would depend on whether a template wrapped the word in a span. The gate still refuses a cell
            # that holds a sentence, because `rule_for` asks whether the region's *words* are values.
            value_holder = value_holder or tag in VALUE_TAGS or bool(classes & VALUE_CLASSES)
            # The wordmark holds its descendants the same way (#936): the stylised ".ai" is a span inside
            # the brand anchor, and both halves are the one word the reader is shown.
            wordmark = wordmark or bool(classes & WORDMARK_CLASSES)
        return context, literal, skip, value_holder, wordmark

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = dict(attrs)
        if tag not in VOID_TAGS:
            self._stack.append((tag, named))
        self._attributes(tag, named)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attributes(tag, dict(attrs))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        context, literal, skip, holder, wordmark = self._states()
        if skip or not data.strip():
            return
        self._words(data, context, _structural_shape(literal, wordmark), holder)

    def _attributes(self, tag: str, attrs: dict[str, str | None]) -> None:
        _, _, skip, holder, wordmark = self._states()
        if skip:
            return
        classes = set((attrs.get("class") or "").split())
        holder = holder or tag in VALUE_TAGS or bool(classes & VALUE_CLASSES)
        for attr in TEXT_ATTRS:
            value = attrs.get(attr)
            if value and value.strip():
                self._words(value, _context(tag, attrs, attr),
                            _structural_shape(tag in LITERAL_TAGS, wordmark), holder)

    def _words(self, text: str, context: str, shape: str | None, holder: bool) -> None:
        permitted: list[tuple[int, int, str]] = []
        for name, pattern in SHAPE_PATTERNS.items():
            permitted.extend((one.start(), one.end(), name) for one in pattern.finditer(text))
        if self._keeps is not None:
            permitted.extend((one.start(), one.end(), "kept term") for one in self._keeps.finditer(text))
        for phrase, rule in self._phrases.items():
            for match in re.finditer(re.escape(phrase), text, re.IGNORECASE):
                permitted.append((match.start(), match.end(), rule))
        line = self.getpos()[0]
        found = list(_WORD_RE.finditer(text))

        def rule_for(match: re.Match[str]) -> tuple[str | None, str | None]:
            """Which rule permits this word, or `None` if the page wrote it in English."""
            start, end = match.start(), match.end()
            inside = next((name for lo, hi, name in permitted if lo <= start and end <= hi), None)
            if inside == "kept term":
                return "kept", inside
            if inside is not None and inside not in GATED_SHAPES:
                return "shape", inside  # a rule about how the text is written needs no region test
            named = self._values.get(match.group(0).casefold())
            if inside is not None and holder:
                return "shape", inside  # a value or a language name, printed where a value stands
            if named is not None and holder:
                return "shape", named  # the product quoting a value it printed
            if shape is not None:
                return "shape", shape  # inside a region a structural shape rules: code or wordmark
            return None, None

        # `name the operator typed`: a region whose own text is nothing but one of the caller's names — a
        # table cell, a card's heading, the topbar's link to the signed-in account. A name is the operator's
        # data, not the product's copy, so a translation of it would mislabel the thing they named. The rule
        # needs the caller to say which names exist, and it only holds when the region says *nothing else*:
        # the same letters inside a sentence are the page talking about the thing, and that copy translates.
        names_only = bool(found) and all(one.group(0).casefold() in self._data for one in found)
        for match in found:
            kind, rule_name = rule_for(match)
            if kind is None and names_only:
                kind, rule_name = "shape", "name the operator typed"
            if kind == "kept":
                self.seen.append(Seen(match.group(0), context, line, kept=rule_name))
            else:
                self.seen.append(Seen(match.group(0), context, line, shape=rule_name))


# The class a template writes when it tells the reader what the guard is told: some copy on this page is
# still English. `p.locale-gap-notice` is one id in the catalog, so the sentence itself is translated.
_NOTICE_RE = re.compile(r"<p[^>]*class=\"[^\"]*\b" + re.escape(NOTICE_CLASS) + r"\b")


def renders_notice(markup: str) -> bool:
    """Whether the page says out loud that part of it is not translated.

    A declaration the reader cannot see is a page claiming it is translated, which is the claim #388 was
    filed against; so the guard requires the notice on any page that declares a gap.
    """
    return bool(_NOTICE_RE.search(markup))


def uses_non_latin_answers(texts: list[str]) -> bool:
    """Whether a set of catalog answers is written in a non-Latin script (#546's discriminator).

    The tooling side of `buncha_ai.i18n.answers_in_other_script`, which is one rule for two callers rather
    than two rules that can drift: the guard asks "why is this English here?", a question with no answer for
    a locale that answers in Latin — it would refuse Pirate for being Pirate. So a locale joins or leaves the
    enforced set by what its catalog holds, not by a name somebody adds to a list.
    """
    return i18n.answers_in_other_script(texts)


def product_values() -> frozenset[str]:
    """The strings the product itself defines: its enum values plus the documented values beside them."""
    return enum_values() | PRINTED_VALUES


def language_names() -> frozenset[str]:
    """The locale tags and language names the language picker shows.

    A language's own name is written in that language, which is why the picker offers `English` next to
    简体中文 rather than translating one into the other; the tag is what a `?lang=` carries (#540).
    """
    return frozenset(i18n.SUPPORTED_LOCALES) | frozenset(i18n.LOCALE_LABELS.values())


def _value_lookup(values: frozenset[str], names: frozenset[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Word \u2192 the *Kept shapes* name that permits it, for the strings only the product can name.

    Each gated shape gets its own entry so a report can say which rule allowed a word: a reviewer reading
    "exempt: value the router or the API prints" can go and check that the product really defines it.
    Single-word entries go in the first mapping and multi-word ones in the second, which the scanner matches
    as a span \u2014 `Pirate English` is one name, not two words the page has to explain separately.
    """
    words: dict[str, str] = {}
    phrases: dict[str, str] = {}
    for group, rule in ((values, "value the router or the API prints"),
                        (names, "language tag or language name")):
        for one in group:
            target = phrases if len(one.split()) > 1 else words
            target.setdefault(one.casefold(), rule)
    return words, phrases


def scan(
    markup: str,
    *,
    keeps: frozenset[str] = frozenset(),
    values: frozenset[str] | None = None,
    names: frozenset[str] | None = None,
    data: frozenset[str] = frozenset(),
) -> list[Seen]:
    """Every Latin word in served markup, each tagged with the rule that permits it (if any).

    Exposed separately from `check_page` because the useful first move on a page is to read this list: a
    word tagged with no rule is a word the page should either translate or declare. `values` and `names`
    default to what the product defines (`product_values()`, `language_names()`), so a caller measuring a
    page cannot quietly widen what counts as a product value; passing them is how a test proves one
    particular word is exempt, or judges markup the product never rendered. ``data`` is the caller's own
    world — the server names, key labels and usernames in the world it seeded — which only the caller can
    name, and which is exempt only where a region says nothing else (see `rule_for` in `_Scanner`).
    """
    lookup, phrases = _value_lookup(product_values() if values is None else values,
                                    language_names() if names is None else names)
    scanner = _Scanner(keeps, lookup, phrases, frozenset(one.casefold() for one in data))
    scanner.feed(markup)
    scanner.close()
    return scanner.seen


def check_page(
    page: str,
    markup: str,
    *,
    declared: tuple[Gap, ...] | None = None,
    keeps: frozenset[str] = frozenset(),
    values: frozenset[str] | None = None,
    names: frozenset[str] | None = None,
    data: frozenset[str] = frozenset(),
) -> PageReport:
    """Judge one rendered page against the gaps it declares.

    ``page`` is the template name, because that is the key `buncha_ai.locale_gaps.PAGE_GAPS` is written
    against. With ``declared`` left out the guard reads the product's own table \u2014 the same table
    `base.html` renders the reader's notice from \u2014 so a page cannot claim a gap the guard has not been
    told about or permit one it has not told the reader about. Passing ``declared`` explicitly is how a test
    judges a what-if: an undeclared region, a ceiling someone raised, a declaration whose copy has gone.

    ``keeps`` is the guide's *Kept Latin* words; ``values`` and ``names`` default to what the product
    defines. The exempt groups are exempt for different reasons, and the reasons are what a reviewer checks:
    a guard that flagged a refusal code or the operator's own name would train a reader to ignore it.
    """
    gaps = gaps_for(page) if declared is None else declared
    seen = scan(markup, keeps=keeps, values=values, names=names, data=data)
    counts: dict[str, int] = {}
    words: dict[str, list[str]] = {}
    lines: dict[str, int] = {}
    for one in seen:
        if one.exempt:
            continue
        counts[one.context] = counts.get(one.context, 0) + 1
        found = words.setdefault(one.context, [])
        if one.word not in found:
            found.append(one.word)
        lines.setdefault(one.context, one.line)

    undeclared = tuple(
        Undeclared(context, tuple(found), lines[context])
        for context, found in sorted(words.items())
        if not any(covers(gap, context) for gap in gaps)
    )
    over = tuple(
        f"{page}: {count} Latin words sit in {gap.name!r} ({', '.join(gap.contexts)}) and the page "
        f"declares at most {gap.max_words} ({gap.reason})"
        for gap in gaps
        if (count := sum(one for context, one in counts.items() if covers(gap, context))) > gap.max_words
    )
    stale = tuple(
        f"{gap.name}: declared for {page!r}, but nothing in it is English any more ({gap.reason}) "
        f"— delete the declaration"
        for gap in gaps
        if not any(covers(gap, context) for context in counts)
    )
    return PageReport(
        page=page, residue=counts, undeclared=undeclared, over=over, stale=stale,
        missing_notice=bool(gaps) and not renders_notice(markup),
    )
