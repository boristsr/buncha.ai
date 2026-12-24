"""The LLM catalog author (#498): the model is asked, and the code is the one that decides.

Nothing here reaches a network. The pattern is the docwriter's (#109): a fake endpoint object injected
in place of an `httpx.Client`, and every guarantee tested on the *deterministic* half — what is lifted
out of a string before the model sees it, what a rejected answer looks like, and which answers are
allowed into a catalog.

That split is the design. A model's taste cannot be asserted, so these tests do not try: they pin the
contract that makes a model's answer safe to commit, which is the half a translation workflow for a real
language will reuse unchanged.
"""
from __future__ import annotations

import json
from io import BytesIO

import pytest
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from scripts.locale import author, briefs, sync, terminology

from buncha_ai import i18n


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload


class _Endpoint:
    """A stand-in endpoint that answers one completion per call, in the order given.

    A prepared item is either the content a model would return, or a :class:`_Response` to pass through
    unchanged for the cases that are not a 200.
    """

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.requests: list[dict] = []

    def post(self, url, headers=None, json=None):
        self.requests.append({"url": url, "headers": headers, "body": json})
        assert self.answers, "the run asked more times than this endpoint was prepared to answer"
        answer = self.answers.pop(0)
        if isinstance(answer, _Response):
            return answer
        return _Response(200, {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]})

    def close(self) -> None:
        pass


PIRATE = briefs.brief_for(i18n.PSEUDO_LOCALE)

# A brief that names the guide and nothing else. #550's strict-keep rule is the *guide's*, so the tests that
# exercise it need a brief that carries one, and they must not depend on the shipped `zh-Hans` brief's wording
# — the rule reads the script of the answer and the rows of the guide, never a brief's prose, and a probe brief
# is what proves that.
ZH = briefs.Brief(locale="zh-probe", language="Simplified Chinese", voice="", terminology_locale="zh-Hans")


# --- what the model is shown, and what is kept from it --------------------------------------------

def test_everything_that_is_not_prose_is_lifted_out_before_the_model_sees_it():
    """An interpolation, a tag, an entity and a literal code span come back byte-identical.

    `<code>` is lifted as a whole element and `<em>` as its tags only — the difference is the whole
    point, and it is what a future `zh-Hans` run depends on: the words between `<em>`s are the copy,
    and what is between `<code>`s is a string the router accepts.
    """
    source = 'Press <em>Edit prices</em> to save %(pct)s%% over <code>fastest</code>, 24h later'
    guarded = author.protect(source)
    assert "<em>" not in guarded.prose
    assert "<code>fastest</code>" in guarded.spans
    assert "%(pct)s" in guarded.spans and "%%" in guarded.spans
    assert guarded.restore(guarded.prose) == source


def test_a_message_id_that_already_carries_a_marker_of_its_own_is_refused():
    """The marker scheme belongs to the guard, so a corpus that uses it would mis-restore silently."""
    with pytest.raises(author.AuthorError):
        author.protect("A label with [[P0]] in it")


def _lines(*texts: str, unit: str = "u", forms: int | None = None) -> list[author.Line]:
    """Lines in the shape `pack` builds them: one `protect` per line, markers numbered per line."""
    return [
        author.Line(unit=unit, form=index, forms=forms or len(texts), raw=text, guarded=author.protect(text))
        for index, text in enumerate(texts)
    ]


def test_the_ask_numbers_the_lines_and_says_what_each_marker_stands_for():
    """A model that does not know what `[[P0]]` is will drop it, and a dropped marker is a broken page."""
    ask = author.user_prompt(_lines("Servers", "Sign out %(name)s?"), PIRATE)
    assert "1. Servers" in ask
    assert "2. Sign out [[P0]]?" in ask
    assert "[[P0]] = %(name)s" in ask
    assert "Pirate English" in ask
    # The voice is the brief's, not the code's: this is the half a second locale changes.
    assert "doubloons" in author.system_prompt(PIRATE)


def test_a_plural_pair_is_asked_as_two_lines_that_say_which_count_each_serves():
    ask = author.user_prompt(_lines("1 server", "%(n)s servers", forms=2), PIRATE)
    assert "count is ONE thing" in ask
    assert "more than one" in ask
    assert "a flourish on the end is not a plural" in ask


def test_each_line_is_asked_with_its_own_marker_numbering():
    """The regression that cost 24 entries of the first full run.

    Marking a batch with one number space reads tidier in the prompt and is what `Guarded.restore`
    cannot honour: it checks an answer against *that line's* spans, so a second plural form told its
    interpolation was `[[P1]]` answered `[[P1]]`, and the check refused a correct translation as an
    invented placeholder. Every line now numbers from zero, and the legend is inline so there is no
    global list to disagree with.
    """
    lines = _lines("<em>cold</em>", "%(count)s models · %(priced)s priced")
    assert "[[P0]]" in lines[0].source and "[[P1]]" in lines[1].source
    ask = author.user_prompt(lines, PIRATE)
    # Line 2's first marker is `[[P0]]`, not `[[P2]]`: the numbering restarts, and the legend the model
    # reads is the one that matches what `restore` will accept.
    assert ask.index("[[P0]] = <em>") < ask.index("[[P0]] = %(count)s")
    assert "[[P2]]" not in ask
    # And an answer in that shape is accepted rather than refused.
    assert not author.validate(
        lines[1], "[[P0]] hull · [[P1]] plunder", PIRATE
    ).reasons


# --- what the answer has to look like -------------------------------------------------------------

def test_the_answer_is_aligned_by_its_numbering_and_not_by_hope():
    """A batch that skipped a line would hand every entry below it its neighbour's translation.

    Nothing about the resulting catalog looks wrong, which is why alignment is verified rather than
    assumed, and why a model that starts numbering at 3 is refused instead of being read positionally.
    """
    assert author.parse_answer("```text\n1. Ahoy\n2. Yer keys\n```", 2) == ["Ahoy", "Yer keys"]
    assert author.parse_answer("- 1) Ahoy\n- 2) Yer keys", 2) == ["Ahoy", "Yer keys"]
    # A long tooltip wrapped across two lines is one answer, not two.
    assert author.parse_answer("1. Ahoy, and a long\nsentence\n2. Yer keys", 2) == [
        "Ahoy, and a long sentence", "Yer keys"
    ]
    for broken in ("1. Ahoy\n3. Third", "1. Ahoy", "Ahoy\nYer keys", "3. Third\n4. Fourth"):
        with pytest.raises(author.AuthorError):
            author.parse_answer(broken, 2)


def test_a_translation_that_begins_with_a_number_is_not_read_as_an_answer_number():
    """`24 hours, arrr` is a column header's translation, not line 24 of an ask that has sixteen."""
    assert author.parse_answer("1. 24 hours, arrr", 1) == ["24 hours, arrr"]


def test_an_answer_that_copies_the_marker_legend_back_loses_the_legend():
    """The ask annotates each line with what its markers stand for; a model that echoes it is not translating it.

    #498's run hit this on the shortest lines in the corpus — `vs %(ratio)s×`, `%(seconds)ss` — where the
    answer and its annotation are almost the same length. The annotation was glued onto the answer as a
    wrapped line, `restore` saw the marker twice, and the entry was refused for duplicating a marker it had
    used once. The refusal was also unwinnable: the reason told the model to put every marker back, which is
    what it had done.
    """
    line = _line("vs %(ratio)s×")
    echoed = "vs [[P0]]×, arrr ([[P0]] = %(ratio)s)"
    assert author._drop_legend(echoed, line) == "vs [[P0]]×, arrr"
    # The answer is now judged for what it is — the English wearing `arrr` — not for a marker count.
    reasons = author.validate(line, echoed, PIRATE).reasons
    assert any("decoration bolted on" in one for one in reasons)
    assert not any("markers were not carried back" in one for one in reasons)
    # Two candidate wordings, each with its legend: the legends come off and the duplicated marker still
    # refuses it. Stripping the echo must not smuggle a two-answer line into the catalog.
    two = "vs [[P0]]× ([[P0]] = %(ratio)s) aince [[P0]]× ([[P0]] = %(ratio)s)"
    refused = author.validate(line, two, PIRATE).reasons
    assert any("duplicated [[P0]]" in one for one in refused)
    # An answer that legitimately holds a bracketed marker is left alone: only this line's own annotation
    # is removed, and never by pattern.
    assert author._drop_legend("See [[P0]] (<code>%(ratio)s</code>)", line) == (
        "See [[P0]] (<code>%(ratio)s</code>)"
    )
    # …and the brackets the *answer* put around an echoed legend go too. The first `zh-Hans` run (#558)
    # wrote the annotation with the punctuation of the language it was writing in, so the fragment removal
    # took the legend out and left a full stop followed by an empty fullwidth pair — an empty Chinese
    # bracket at the end of a tooltip, which every check then waved through because it is punctuation, not
    # a word.
    long = _line("the enable is refused%(reason)s")
    echoed_wide = "启用操作会被拒绝（[[P0]] = %(reason)s）"
    assert author._drop_legend(echoed_wide, long) == "启用操作会被拒绝"


def test_the_ask_states_the_marker_order_the_check_enforces():
    """The ask and the check are one contract, and since #560 that contract has two kinds.

    #558 ended the first contradiction: the prompt told the model to put markers "wherever it reads
    best" while the check refused any move, and the refusal landed on the natural Chinese word order
    of `Needs %(need)s … in the last %(hours)s h`. #560's ruling (comment 23240) then split the
    contract by what the span *is*: a named placeholder's name travels with its value, so its position
    carries nothing and the answer may say the window before the count — the corpus units that carry
    more than one named placeholder translate naturally instead of staying English. A tag, an entity
    or a `<code>` element carries meaning by where it sits — `<code>fastest</code>` under the column
    that means *cheapest* is a page that lies — so those keep the byte-order contract. The prompt
    states the order the check enforces for each kind, and this test pins both halves: the ask grants
    what the judge accepts, and refuses what the judge refuses.
    """
    for brief in (PIRATE, briefs.brief_for(i18n.ZH_HANS_LOCALE)):
        prompt = author.system_prompt(brief)
        assert "may sit wherever" in prompt, \
            f"{brief.locale} was not told a named marker may move"
        assert "the position the English line has it" in prompt, \
            f"{brief.locale} was not told markup markers keep the English position"
    # The named kind is order-free: the window-first answer #558's docstring called the natural
    # translation of this very line, and the ruling buys it.
    window = "Needs %(need)s served in the last %(hours)s h."
    assert not author.validate(_line(window), "最近 [[P1]] h 先要 [[P0]] 个请求。", ZH).reasons
    # The markup kind keeps the order: the same line's markers with a tag among them, tag moved.
    assert "protected spans moved out of order" in author.validate(
        _line("Show <em>%(count)s</em> in %(hours)s h"),
        "显示 [[P2]][[P0]][[P1]] 在 [[P3]] h", ZH,
    ).reasons


def test_a_named_span_may_trade_places_but_may_not_disappear():
    """#560's ruling makes position free and presence the invariant: every name, exactly as many times.

    The old contract defended a non-risk — a named placeholder cannot hold the wrong value, because
    the name travels with it — while refusing the natural word order of the first real language. What
    remains for the named kind is the multiset: the names the line had, the count the line had them
    at, and none the line did not have. A repeated name is the case the count keeps honest:
    `%(count)d fault / %(count)d faults` hands the line two, and an answer carrying one has dropped a
    value the page needs.
    """
    window = "Needs %(need)s served in the last %(hours)s h."
    reasons = author.check_pair(window, "最近 %(hours)s h 先要服务。", ZH).reasons
    assert any("named spans lost" in one and "%(need)s" in one for one in reasons), reasons
    reasons = author.check_pair(window, "最近 %(hours)s h 先要 %(need)s，还有 %(extra)s。", ZH).reasons
    assert any("never had" in one and "%(extra)s" in one for one in reasons), reasons
    plural = "%(count)d fault / %(count)d faults"
    assert not author.check_pair(plural, "共 %(count)d 个故障 / %(count)d 个故障", ZH).reasons
    assert any("named spans lost" in one for one in
               author.check_pair(plural, "共 %(count)d 个故障", ZH).reasons)


def test_the_ask_states_the_quoting_rule_the_check_enforces():
    """A quote is a marker too, and the model is told what to do with one before it is refused for it.

    `&#8220;` and `&#8221;` come back as `[[Pn]]` markers, and the model's instinct is to wrap the whole
    thing in Chinese brackets — which is right when the English quotes nothing and wrong when it has already
    quoted it. 3 of the re-asked entries nested a second pair of quotes *after* the check existed, because
    the check refused a shape the ask had never mentioned (#558). The shared phrase is the pairing: the ask
    says "Quote it once" and the refusal says "quote it once", so a change to one lands on the other.
    """
    for brief in (PIRATE, briefs.brief_for(i18n.ZH_HANS_LOCALE)):
        prompt = author.system_prompt(brief)
        assert "quotation mark" in prompt and "Quote it once" in prompt, \
            f"{brief.locale} was refused for nested quotes it was never told about"
    nested = "The engine answered &#8220;no such route&#8221; to this attempt."
    reasons = author.check_pair(nested, "引擎回答 「&#8220;无此路由&#8221;」 的这次尝试。", ZH,
                                msgid="probe-id").reasons
    assert any("quote it once" in one for one in reasons), reasons


# --- the checks, which are what makes a commit safe -------------------------------------------------

def _line(text: str) -> author.Line:
    return author.Line(unit=text, form=0, forms=1, raw=text, guarded=author.protect(text))


def _refused(text: str, translation: str) -> tuple[str, ...]:
    return author.validate(_line(text), translation, PIRATE).reasons


def test_a_translation_that_lost_a_placeholder_is_refused():
    """A dropped `%(name)s` is a page that prints `Scuttle the matey?` where it meant a named key."""
    reasons = _refused("Revoke %(name)s?", "Scuttle the matey?")
    assert len(reasons) == 1 and "markers were not carried back" in reasons[0]
    assert "missing [[P0]]" in reasons[0]
    assert not author.validate(_line("Revoke %(name)s?"), "Scuttle [[P0]], matey?", PIRATE).reasons


def test_echoing_the_literal_instead_of_the_marker_is_refused():
    """The reason the ask shows a marker and not the interpolation.

    An answer that writes `%(name)s` back is *almost* right, and the temptation is to let it through.
    It is refused because the guarantee is then situational: the same leniency for a tag lets the model
    re-write `href` too, and a span the model retyped is not the span the code holds. The retry that
    follows is told exactly this, in the wording the model can act on.
    """
    assert "markers were not carried back" in " ".join(_refused("Revoke %(name)s?", "Scuttle %(name)s?"))


def test_a_translation_that_swapped_two_protected_spans_is_refused():
    """`restore` happily puts markers anywhere, so this check is what keeps two values from trading places.

    Since #560's split this is the **markup kind**'s contract: tags, entities and `<code>` elements
    keep the order of the non-prose spans, because `<code>fastest</code>` printing under the column
    that means cheapest is a page that lies. The model may re-link whichever words it likes. The
    named kind — `%(name)s` — is the test above: it may trade places, because the name travels with
    its value and its position carries nothing.
    """
    source = "From <code>fastest</code> to <code>cheapest</code>"
    reasons = _refused(source, "[[P1]] to [[P0]]")
    assert reasons == ("protected spans moved out of order",)
    # The positive control is a real re-wording rather than the English with `arrr` on it: since #498 ruled
    # that a tail is not a translation, `From [[P0]] to [[P1]], arrr` is itself a refusal and proves
    # nothing about span order.
    assert not author.validate(
        _line(source), "Saillin' tae [[P0]], plunderin' tae [[P1]]", PIRATE
    ).reasons


def test_markup_the_line_never_had_is_refused_whether_or_not_it_was_moved():
    """A `<b>` the model added is not a decoration, it is markup the template never declared."""
    reasons = _refused("Servers", "Ye <b>Olde</b> Servers")
    assert any("markup the line never had" in one for one in reasons)
    assert any("markup characters added" in one for one in reasons)


def test_numbers_are_not_traded_for_flavour():
    """A header that says `24 h` and a header that says `a day` are two different measurements."""
    assert "numbers dropped: 24" in _refused("Errors (24 h)", "Errors in a day, arrr")
    assert "numbers added: 3" in _refused("Errors", "3 kinds o' errors, arrr")


def test_a_figure_glued_to_its_unit_is_the_same_figure():
    """`24h` carries no numeric *token*, so an answer that split it was refused for inventing a number.

    The docwriter's number rule looks for whole numeric tokens, which is how it catches a rewrite trading
    `24 h` for `a day`. Applied to a translation it caught the guide's own ruling instead: the corpus writes
    `Total tokens (24h)` — digits with no word boundary around them, because a unit letter is a word
    character — and `docs/terminology.md` answers it as `24 小时总计 Tokens`, which is how Chinese writes a
    duration. Under the token reading the English held no number and the answer held one, so the figure the
    line was *handed* came back as an invention. A run of digits is the figure; putting a space between it
    and what it counts is prose, not arithmetic. Rounding is still caught, and so is a figure that appears
    where the line never had one.
    """
    assert author.figures("Total tokens (24h)") == {"24"}
    assert not author.check_pair("Errors (24h)", "Yer 24 hour errors", PIRATE).reasons
    assert "numbers added: 24" in _refused("Errors", "24h o' errors, arrr")
    assert "numbers dropped: 1.5" in _refused("Errors (1.5x)", "Errors multiplied, arrr")


def test_a_number_the_english_spelled_out_is_not_one_the_answer_invented():
    """`at one waiter and at twenty` states 1 and 20, and an answer that prints them invented nothing.

    The added-figure rule compares digits, and English states a small count in words while every language
    this corpus is translated into writes it in digits: 1 小时 for `one hour`, 1000 for `per thousand
    characters`. 127 of the 1,145 message ids state a figure that way, and the second `zh-Hans` run (#558)
    refused entries for it — `numbers added: 1, 20` on the tooltip whose own English says 1 and 20, the same
    class as `24 小时总计 Tokens` being refused for a figure the line was handed.

    The licence is one-directional on purpose, and the asserts below hold both directions. A figure the
    English wrote in digits may not be lost, and `spelled_figures` is *not* used there: an answer may write
    三十五 for a spelled-out figure, which is that language's own numeral rather than a digit the check
    should demand. What stays refused is a magnitude the English never stated in either form — 3 for
    `a few requests`, 300 on a line that says 1 and 20, 24 on an `Errors` header.
    """
    zh = briefs.brief_for(i18n.ZH_HANS_LOCALE)

    line = "The same milliseconds mean different things at one waiter and at twenty."
    assert author.spelled_figures(line) == {"1", "20"}
    assert not author.check_pair(line, "同一批毫秒数，在 1 个等待者和 20 个等待者处含义不同。",
                                 zh, msgid="probe-id").reasons

    assert author.spelled_figures("Each bar covers one hour") == {"1"}
    assert not author.check_pair("Each bar covers one hour", "每个条形覆盖 1 小时", zh,
                                 msgid="probe-id").reasons
    assert author.spelled_figures("%(prefill)s ms per thousand characters") == {"1000"}
    assert author.spelled_figures("two hundred servers") == {"200"}, "a magnitude with a count in front"

    # The rule's own purpose, unchanged: a figure that is nowhere in the English.
    assert author.spelled_figures("a few requests") == set()
    assert "numbers added: 3" in author.check_pair("A few requests wait.", "3 个请求在等待。", zh,
                                                   msgid="probe-id").reasons
    assert "numbers added: 300" in author.check_pair(line, "1 个等待者与 300 个等待者。", zh,
                                                     msgid="probe-id").reasons
    assert "numbers dropped: 24" in author.check_pair("Errors (24 h)", "错误统计（按天）。", zh,
                                                      msgid="probe-id").reasons

    # The ask says what the check now enforces, so a run is not refused for a shape it was never told it
    # may use — the pairing #560's fix pinned for the marker order.
    ask = author.system_prompt(zh)
    assert "spells out" in ask and "digits" in ask, "the check licences digits the ask never mentioned"


def test_a_ruled_row_licenses_the_figures_it_states():
    """#567: the table rules `Last hour` as `最近 1 小时` — a digit the English never wrote.

    The ruling puts the number ruling in `docs/terminology.md` and extends the digit-run check only as the
    table requires: a *Ruled entries* row states the figures of the id it rules, and the added-figure check
    reads them from the row — the table as data, the way `keeps_for` reads the *Overrides* column. Without
    the licence the guide's own copy would be refused by the judge it is fed to
    (`tests/test_terminology.py`), and the hour the window names could not be written as the numeral the
    ruling demands.

    The licence is the row's, not the locale's, and it licenses that row's wording only: a digit the row
    does not state is still an invention, and a spelling of the ruled numeral is still not the ruled
    wording — which the whole-id check refuses.
    """
    assert author.check_pair("Last hour", "最近 1 小时", ZH, msgid="Last hour").ok

    spelled = author.check_pair("Last hour", "最近一小时", ZH, msgid="Last hour")
    assert not spelled.ok
    assert any("rules this whole id" in one for one in spelled.reasons)

    invented = author.check_pair("Last hour", "最近 2 小时", ZH, msgid="Last hour")
    assert not invented.ok
    assert any("numbers added: 2" in one for one in invented.reasons)


def test_the_spelling_ruling_does_not_read_figures_back():
    """#567 decision 3: no inverse numeral-reading table — the digit-run shape keeps #564's fix.

    "A small count with no unit may be spelled" is a ruling about wording, and the check stays a digit-run
    check: reading 两 back would be the per-locale machinery the ruling refused. So a figure the English
    wrote in digits may still not be lost (decision 5: #564 stands), and a spelled small count passes only
    where it carries no digits at all — an English figure stated in words.
    """
    dropped = author.check_pair("2 models", "两个模型", ZH, msgid="2 models")
    assert not dropped.ok
    assert any("numbers dropped: 2" in one for one in dropped.reasons)

    assert author.check_pair("one model", "一个模型", ZH, msgid="one model").ok
    assert author.check_pair("one model", "1 个模型", ZH, msgid="one model").ok


def test_a_quoted_span_is_quoted_once():
    """A bracket wrapped around a span the English already quotes prints the name inside two quote marks.

    `&#8220;` and `&#8221;` are protected spans whose contents are prose, so an answer translating the
    words between them is fine; putting 「」 around the whole span is not, and 6 accepted `zh-Hans` entries
    came out as 「“无此路由”」 (#558). The positive controls are the two shapes that must stay accepted: a
    bracket quoting a name the English does not quote, which `docs/terminology.md` rules as an answer
    (「错误 / 不支持」这一列), and the entities with nothing wrapped around them.
    """
    zh = briefs.brief_for(i18n.ZH_HANS_LOCALE)
    nested = "在该密钥行中，引擎返回 「&#8220;无此路由&#8221;」 的尝试。"
    assert "quotes nested" in " ; ".join(
        author.check_pair("Attempts on this key's rows that an engine answered &#8220;no such route&#8221; for.",
                          nested, zh, msgid="probe-id").reasons)
    # Same defect in the other nesting order, which is the shape the run actually produced 12 times, and
    # the one spelled as characters rather than entities.
    inside = "引擎回答了 &#8220;「无此路由」&#8221; 的尝试。"
    assert "quotes nested" in " ; ".join(
        author.check_pair("Attempts on this key's rows that an engine answered &#8220;no such route&#8221; for.",
                          inside, zh, msgid="probe-id").reasons)
    assert author._NESTED_QUOTES.search("引擎回答 「“无此路由”」 的尝试")
    assert author._NESTED_QUOTES.search("引擎回答 “「无此路由」” 的尝试")

    once = "在该密钥行中，引擎返回 &#8220;无此路由&#8221; 的尝试。"
    assert not author.check_pair("Attempts on this key's rows that an engine answered &#8220;no such route&#8221; for.",
                                 once, zh, msgid="probe-id").reasons
    bracketed_name = "「错误 / 不支持」这一列把两个计数放在同一格里。"
    assert not author.check_pair("The pair in the Errors / Unsupported column.", bracketed_name, zh,
                                 msgid="probe-id").reasons


def test_a_term_the_locale_must_not_translate_survives_or_the_answer_is_refused():
    """`Tok/s` is what a column says the column holds, and a locale that rewords it unlabels the figure."""
    assert any("terms to keep" in one for one in _refused("Tok/s avg", "The mean o' speed, arrr"))
    assert not author.validate(_line("Tok/s avg"), "Tok/s avg, arrr", PIRATE).reasons


def test_a_translation_that_invents_a_unit_is_refused():
    """The other half of the keep-term rule, and the one the first full run actually hit.

    `Tokens` came back as `Tok/s, arrr`, and four tooltips that said "completion tokens" said
    "completion Tok/s" — a rate printed where the page counts. A term on the keep list is a unit or a
    product name, so it is not prose and may not move in *either* direction: putting one in where the
    English had none makes a column claim a measurement it does not hold, which is the same failure as
    a number appearing out of nowhere, and is refused the same way.
    """
    assert any("never used" in one and "Tok/s" in one for one in _refused("Tokens", "Tok/s, arrr"))
    assert any("never used" in one for one in _refused(
        "completion tokens over the window", "completion Tok/s o'er the window"))
    # A term the English used stays fine, and so does a prose word that merely shares letters with one.
    assert not author.validate(_line("Tok/s avg"), "the mean Tok/s, arrr", PIRATE).reasons
    assert not author.validate(_line("the router asked"), "the router be askin', arrr", PIRATE).reasons


def test_an_answer_giving_two_candidates_for_one_line_is_refused_by_name():
    """A short fragment out of context invites `engine: [[P0]] [[P0]] engine, arrr` — two answers, one line.

    Refusing it is easy; the useful part is telling the model *that* is what it did. "Put every marker
    back" reads as a formatting complaint and the retry comes back with the same pair.
    """
    reasons = _refused("engine: %(label)s", "[[P0]] [[P0]] engine, arrr")
    assert any("two answers" in one for one in reasons)
    assert any("marker" in one for one in reasons)


def test_an_answer_that_echoes_the_english_before_answering_is_refused():
    """On a long tooltip the model often writes both wordings, and the parser joins them into one entry.

    Not identical to the English, so the rule below misses it; within the length a sentence is allowed, so
    that misses it too. The page would get the English sentence and its translation, which is the shape
    #353's acceptance test — a reader can tell what they are looking at — exists to rule out.
    """
    source = ("How this row answers a capability question: what an operator declares here beats "
              "what a wire was observed doing, and both beat the engine's own answer.")
    both = (f"{source} What this row says about a capability be what an operator declares here, "
            "and that beats what a wire was seen doin'.")
    reasons = _refused(source, both)
    assert any("carries the English" in one for one in reasons)
    # Sharing a *phrase* with the English is not an echo, and a locale that had to keep a clause of a
    # tooltip for the meaning to survive would otherwise be refused for it.
    half = ("What an operator declares here beats what a wire was seen doin', arrr — and that is the "
            "order o' things the page follows.")
    assert not author.validate(_line(source), half, PIRATE).reasons


def test_nothing_may_render_the_english_unchanged():
    """#388's rule, and the one the maintainer kept when he freed the model to rename everything."""
    assert "the answer is the English unchanged" in _refused("Servers", "Servers")
    # Renaming the thing a header names is allowed: the ruling is *"No vessels in the fleet is fine"*.
    assert not author.validate(_line("No servers yet"), "No hulls in these waters", PIRATE).reasons


def test_a_column_header_that_comes_back_as_a_paragraph_is_refused():
    """The surviving half of the decoration rule: a label stays a label, or the table it heads breaks."""
    reasons = _refused("Servers", "Here lie the servers that sailed from these waters, arrr")
    assert any("too long" in one for one in reasons)
    # The same length is fine on a sentence, which is what the two budgets are for.
    assert not author.validate(_line("Servers"), "Ye Olde Servers", PIRATE).reasons


def test_an_empty_answer_is_refused_because_a_blank_cell_is_not_a_translation():
    assert "the answer is empty" in _refused("no text", "   ")


def test_a_sentence_gets_the_looser_budget_and_a_label_does_not():
    """`endswith((".?", "!"))` asks whether an id ends in the literal `.?`, so prose never got its branch.

    Every full stop in the corpus — 525 ids, the majority — was measured against a nav item's bound,
    which is how a faithful 560-character rendering of a 284-character tooltip was refused as "too long
    for what it is". The length a tooltip is, judged as though it were a column header.
    """
    body = "How the engine reported this model's own state on that engine"
    assert PIRATE.budget(f"{body}.") > PIRATE.budget(f"{body}:")
    assert PIRATE.budget(f"{body}?") > PIRATE.budget(f"{body}:")
    assert PIRATE.budget(f"{body}!") > PIRATE.budget(f"{body}:")


def test_an_abbreviation_of_what_the_english_spelled_out_is_not_a_lie():
    """The one direction the keep-term rule had wrong, and the gloss that separates the two cases.

    `Tokens` come back as `Tok/s, arrr`: a rate printed under a count, refused. `tokens per second` come
    back as `Tok/s`: the same figure, shorter, allowed — a locale is entitled to the unit the rest of
    the page uses. Only the brief knows which is which, so the difference is data.
    """
    assert not author.check_pair(
        "both prefer a warm model, then live tokens per second for fastest",
        "baith prefer a warm model, then live Tok/s for the fastest", PIRATE,
    ).reasons
    assert any("never used" in one for one in
               author.check_pair("Tokens", "Tok/s, arrr", PIRATE).reasons)
    # A product name has no gloss, so it is never a fair abbreviation of the word "router".
    assert any("never used" in one for one in author.check_pair(
        "the router answered this itself", "the buncha.ai answered this itself", PIRATE).reasons)


# --- the same checks on a finished pair, which is how the committed catalog is judged ---------------


def test_a_flourish_bolted_on_the_end_of_an_english_label_is_not_a_translation():
    """#498's rule: the identical-answer check has a loophole, and this is the shape that walks through it.

    182 of the catalog's 1,126 ids came back as the English with a flavour word on the end, which is not
    the English byte-for-byte and translates nothing either. Recognition is done on the *shape*, not
    against a list of interjections, so the case that matters most is the one a word list would miss:
    `scuttle` is Pirate's own flavour and no list of interjections carried it.
    """
    reasons = author.check_pair("Error rate", "Error rate, matey", PIRATE).reasons
    assert any("decoration bolted on" in one for one in reasons)
    # A flavour word nobody declared is caught the same way, which is the whole reason the rule is written
    # as a shape rather than a vocabulary.
    assert any("decoration bolted on" in one
               for one in author.check_pair("Error rate", "Error rate, scuttle", PIRATE).reasons)
    # The tail is named back to the model, because "not a translation" on its own does not say what to fix.
    assert "matey" in reasons[0]
    # A placeholder is not a word, so an echo that hides its tail behind one is still an echo.
    assert any("decoration bolted on" in one
               for one in author.check_pair("as %(name)s", "as %(name)s, arrr", PIRATE).reasons)


def test_a_sentence_that_bolted_a_flourish_on_before_its_full_stop_is_refused():
    """The rule has to see the echo on a *sentence*, not only on a label — and the full stop was the hole.

    The shipped catalog carries 45 of these: a tooltip answered as the English it was given with `, matey`
    where its `.` used to be. The tail was always visible to `_split_flourish`; what failed was the
    comparison, which compared a head ending `requests,` against a source ending `requests.` and found them
    different. A line whose only change is its terminal punctuation and a flavour word is the English.
    """
    for source, written in (
        ("Latest 100 requests.", "Latest 100 requests, arrr."),
        ("Could it start there?", "Could it start there, arrr?"),
        ("No active keys.", "No active keys, arrr."),
        ("— last %(count)s hour.", "— last %(count)s hour, matey."),
        ("Click a bar below, or set a period under it, to read one fixed range instead.",
         "Click a bar below, or set a period under it, to read one fixed range instead, matey."),
    ):
        reasons = author.check_pair(source, written, PIRATE).reasons
        assert any("decoration bolted on" in one for one in reasons), f"{written!r} passed as {source!r}"
    # A sentence that is genuinely re-worded keeps its full stop and is not this rule's business.
    assert not author.flourish_tail("No servers yet.", "No hulls in these waters yet.")


def test_an_answer_that_begins_with_the_english_and_goes_on_is_refused():
    """Two shapes `flourish_tail`'s tail walk cannot reach, both of which #498's run produced.

    A tail that carries a word the English used (`Engine API key the engine's secret code` — the walk stops
    on `engine's`) and an English repeated instead of translated (`Pin` → `Pin The Pin` — the last token is
    an English word, so there is no tail to strip) are both the line it was given, with something added.
    Matching the word *sequence* at the front of the line is what sees them, and it is what a locale that
    must keep Latin names would need too: `buncha.ai` answered as `buncha.ai the router of the name` is
    not a translation of anything.
    """
    for source, written in (
        ("Engine API key", "Engine API key the engine's secret code"),
        ("Pin", "Pin The Pin"),
        ("Cached / Uncached in", "Cached / Uncached in Cached / Uncached in, yarr"),
        ("Held", "Held the line fast"),
    ):
        reasons = author.check_pair(source, written, PIRATE).reasons
        assert any("decoration bolted on" in one for one in reasons), f"{written!r} passed as {source!r}"
    # A prefix that re-words is the work, not the failure: none of these begins with the English.
    for source, written in (("API key", "Yer API key"), ("Pin", "The Pin"), ("Servers", "Ye Olde Servers"),
                            ("Model", "The vessel")):
        assert not author.english_head(source, written), f"{written!r} is a re-wording of {source!r}"
    # An answer that is the English and nothing more is the *identical* rule's to refuse, not this one:
    # the head rule needs the answer to be longer than the line it was given.
    assert not author.english_head("OpenAI /v1", "OpenAI /v1")


def test_a_line_that_moves_or_adds_words_is_not_a_flourish():
    """The rule must not refuse the work it exists to encourage.

    A prefix does real translation, a tail that changes the wording is a re-wording rather than a stamp,
    and an answer that keeps only *part* of the English is a different failure the length and keep-term
    checks own. Each of these is the shape the author writes when it is doing its job.
    """
    for source, written in (
        ("API key", "Yer API key"),
        ("Load wait (ms)", "Waitin' for the haul (ms)"),
        ("Errors by class", "What went wrang, an' why"),
        ("cold", "stone cold"),
    ):
        assert not author.flourish_tail(source, written), f"{written!r} is a re-wording of {source!r}"
    # An answer that is *only* decoration — `Apply` → `Aye` — is not the English with a tail on it. It is a
    # label that lost its meaning, which is a different question and not this rule's to answer.
    assert not author.flourish_tail("Apply", "Aye")


def test_an_answer_in_another_script_may_not_hand_the_english_back_with_words_added():
    """#533's decision 2: `Error rate` → `错误 Error rate` translated nothing, and passed every check.

    Both flourish rules walk ASCII words, so a Chinese word is *invisible* to them: the answer's bare
    wording compares equal to the English's and the entry looked translated while the page rendered
    English. A non-Latin model's cheapest way to look translated is exactly that shape, so the missing
    rule is here — and the refusal has to name the surviving words, because the alternative fix is
    declaring a term the brief never listed, which is one edit rather than another draw.
    """
    for source, written in (
        ("Error rate", "错误 Error rate"),                 # the pilot's failure, appended
        ("Conversation residency", "Conversation residency 会话保持"),
        ("Revoked on", "撤销时间 Revoked on"),
        ("Servers", "服务器 Servers"),
    ):
        reasons = author.check_pair(source, written, PIRATE).reasons
        assert any("hands the English back" in one for one in reasons), f"{written!r} passed as {source!r}"
        assert any("keep_terms" in one for one in reasons), (
            f"the refusal for {written!r} does not name the fix a brief edit would be"
        )
    # The words it names are the English ones it is still saying, so a reviewer can find them.
    refusal = author.check_pair("Error rate", "错误 Error rate", PIRATE).reasons[0]
    assert "`Error`" in refusal and "`rate`" in refusal, refusal


def test_a_line_rewritten_in_another_script_is_accepted_however_much_it_keeps():
    """The rule is about the line still standing, not about a locale keeping Latin words.

    A translated quantity word, a kept unit, a kept product name and a full sentence that carries its
    placeholders are all the work this pipeline exists to do. Each keeps *some* English and none of them
    keeps the English's wording, which is the distinction the rule has to hold: refusing these would
    push a locale to invent Chinese names for protocols, which #533 rules is worse than English.
    """
    for source, written, msgid in (
        ("Error rate", "错误率", None),
        ("Avg TTFT (ms)", "平均 TTFT (ms)", "Avg TTFT (ms)"),
        ("Tok/s avg", "Tok/s 平均", "Tok/s avg"),
        ("No servers yet.", "这里还没有服务器。", None),
        ("Revoke %(name)s?", "撤销 %(name)s？", None),
        ("Every windowed column below covers the last <strong>%(hours)s h</strong>.",
         "下方所有窗口列的数据范围均为最近 <strong>%(hours)s h</strong>。", None),
        # An id made only of terms has no wording left to survive once spans and keep-terms are lifted.
        ("OpenAI /v1", "OpenAI /v1", "OpenAI /v1"),
    ):
        assert not author.check_pair(source, written, PIRATE, msgid=msgid).reasons, (
            f"{written!r} was refused as {source!r}"
        )
    # `name_ids` is the permission the other half of this rule needs: a protocol name answered as
    # itself, plus a gloss, is correct copy — and refusing it would ask the model to invent a name.
    assert not author.check_pair("OpenAI /v1", "OpenAI /v1 （协议）", PIRATE,
                                 msgid="OpenAI /v1").reasons
    assert any("hands the English back" in one
               for one in author.check_pair("OpenAI /v1", "OpenAI /v1 （协议）", PIRATE).reasons)


def test_the_rule_reads_the_answers_script_and_not_the_brief():
    """One brief, two answers, opposite verdicts — which is what keeps #498's ruling intact.

    `Yer status` is the English clothed, and 85 shipped Pirate entries are that shape: #498 rules a
    flavour locale clothes the English rather than rewriting it, and a new rule must not re-open a
    locale the maintainer signed off. `状态 Yer`-style answers are the same *idea* in a language that is
    expected to say the line in its own words. No word list can tell 错误 from yer, so the discriminator
    is the answer's own script, per entry, and no brief can loosen it.

    The shipped catalogs are part of the assertion: if a future locale's answers ever carry non-Latin
    letters, or this rule ever widens, Pirate's 100 % catalog stops passing here rather than silently
    rendering English under Chinese-looking decoration.
    """
    assert not author.check_pair("Status", "Yer status", PIRATE).reasons
    assert any("hands the English back" in one
               for one in author.check_pair("Error rate", "错误 Error rate", PIRATE).reasons)
    assert not author.in_other_script("Yer status, arrr")
    assert author.in_other_script("错误率")
    # Accented Latin is still Latin: the discriminator is the script, not the ASCII range.
    assert not author.in_other_script("Taux d'erreur")

    for locale in (i18n.PSEUDO_LOCALE, i18n.SOURCE_LOCALE):
        for message in _catalog(locale):
            if not message.id or not message.string or message.fuzzy:
                continue
            answer = str(message.string)
            assert not author.in_other_script(answer), (
                f"{locale} carries a non-Latin answer ({message.id!r} → {answer!r}), so #533's "
                "sprinkled-English rule applies to it and the shipped file has to be re-authored"
            )
            assert not author.english_left_standing(message.id, answer, PIRATE), message.id


def test_the_unit_header_permission_is_granted_by_id_and_by_nothing_else():
    """The ruling's exemption, applied by id — and absent when the caller cannot name one.

    `Avg TTFT (ms)` is a measurement and its unit, so a column answering it as the English plus a flourish
    says exactly what the column holds and is accepted. `TTFT (ms)` answering the same way is refused while
    the caller names no id, because the exemption is a permission and an unnamed entry holds none. Nothing
    about the answer differs between the two asks: only the id does, which is why the list has to be
    declared in the brief rather than guessed at check time.
    """
    assert not author.check_pair("Avg TTFT (ms)", "Avg TTFT (ms), arrr", PIRATE,
                                 msgid="Avg TTFT (ms)").reasons
    assert any("decoration bolted on" in one
               for one in author.check_pair("Avg TTFT (ms)", "Avg TTFT (ms), arrr", PIRATE).reasons)
    # A measurement header is not exempt from the no-English rule either: bare English is still bare English.
    assert any("English unchanged" in one
               for one in author.check_pair("TTFT (ms)", "TTFT (ms)", PIRATE, msgid="TTFT (ms)").reasons)


def test_a_keep_term_is_measured_as_a_word_and_not_as_letters_inside_one():
    """#550's `ms` row is held to whole words, because `Params` contains `ms`.

    A keep list read as a substring makes every line that happens to contain the letters of a short unit owe
    that unit: 参数 read as a translated `ms`, and twenty of the forty corpus ids containing `ms` were ordinary
    words with the unit hiding inside them (`params`, `items`, `administrator`). The bound is letters rather
    than `\b` for the opposite reason: an answer in another script glues the unit to its own wording
    (`平均ms`), and `\\b` is a boundary against `\\w`, which counts 平 as a word character — so the boundary
    would not see the one thing the row exists to keep.

    The plural tail is the same problem in the other direction: the table holds `cookie` and `slug`, the copy
    writes `cookies` and says "not a slug", and a plural that stopped the rule firing is where an answer
    could most easily translate the term.
    """
    assert not author.check_pair("Params", "参数", ZH, msgid="Params").reasons
    assert not author.check_pair("administrator", "管理员", ZH, msgid="administrator").reasons
    reasons = author.check_pair("Avg latency (ms)", "平均延迟", ZH, msgid="Avg latency (ms)").reasons
    assert any("terms to keep were translated: ms" in one for one in reasons), reasons
    assert not author.check_pair("Avg latency (ms)", "平均延迟ms", ZH, msgid="Avg latency (ms)").reasons

    slug = ("Roll a generated label into this box. Spaces, not a slug: this label is for people, not for "
            "client configs.")
    assert not author.check_pair(slug, "在此输入生成的名称。这里用的是显示名称而非 slug：它给人看，不给客户端配置用。",
                                 ZH, msgid=slug).reasons
    reasons = author.check_pair(slug, "在此输入生成的名称。这里用的是显示名称而非标识：它给人看，不给客户端配置用。",
                                ZH, msgid=slug).reasons
    assert any("terms to keep were translated: slug" in one for one in reasons), reasons
    # A keep list decides the *credential* sense too, and only the word it holds: `cookie` stands, and the
    # guide's `Never write` list is what stops a locale-wide keep from swallowing `token`, which is ruled per
    # id instead (#533's decision 3).
    assert not author.check_pair("The browser holds a session cookie.", "浏览器持有一个会话 cookie。", ZH,
                                 msgid="The browser holds a session cookie.").reasons
    reasons = author.check_pair("The browser holds a session cookie.", "浏览器持有一个会话浏览器标记。", ZH,
                                msgid="The browser holds a session cookie.").reasons
    assert any("cookie" in one for one in reasons), reasons


def test_an_answer_in_another_script_may_not_leave_latin_the_locale_never_declared():
    """#550's build: `每个请求的 token 数` translated the words that were asked and failed nothing.

    The hole left by refusing the whole-line echo is one word wide. Both flourish rules walk ASCII words, so
    a single surviving English word is invisible to them, and :func:`english_left_standing` fires only when
    **every** word survives. Over ~1,100 entries that is a catalog quietly re-importing English one word at a
    time with only a person's eyes between it and a reader — so the guide decides what is allowed, and a brief
    with no guide is not held to one: Pirate clothes the English (#498) and its answers are Latin anyway.

    The refusal names the four places a Latin word is permitted, because the fix for a word the reader pastes
    is one row in `docs/terminology.md`, not another draw from the model.
    """
    reasons = author.check_pair("tokens per request", "每个请求的 token 数", ZH,
                                msgid="tokens per request").reasons
    assert any("in Latin" in one and "`token`" in one for one in reasons), reasons
    assert any("docs/terminology.md" in one for one in reasons), reasons
    assert not author.check_pair("An agent token authenticates the admin API.", "代理令牌用于对管理 API 鉴权。",
                                 ZH, msgid="An agent token authenticates the admin API.").reasons

    # A kept word and an unruled one sitting side by side: the distinction the rule exists to make.
    assert not author.check_pair("OpenAI-compatible engines", "OpenAI 兼容的引擎", ZH,
                                 msgid="OpenAI-compatible engines").reasons
    reasons = author.check_pair("OpenAI-compatible engines", "OpenAI compatible 引擎", ZH,
                                msgid="OpenAI-compatible engines").reasons
    assert any("`compatible`" in one and "OpenAI" not in one for one in reasons), reasons

    # What the *Kept shapes* table licenses where the word sits: a backquoted literal, a settings key, an
    # address and a door path. Refusing these would ask a Chinese answer to mis-spell a string the reader pastes.
    for source, written in (
        ("Set `queue_full` to reject traffic", "设置 `queue_full` 以拒绝流量"),
        ("engine_url is the address the router calls", "engine_url 是路由器调用的地址"),
        ("Use https:// on the engine URL", "引擎 URL 请使用 https://"),
        ("a /v1/messages client can route here", "/v1/messages 客户端可以路由到此服务器"),
    ):
        assert not author.check_pair(source, written, ZH, msgid=source).reasons, (source, written)

    # #498's ruling, untouched: the same answer through a brief that names no guide.
    assert not author.check_pair("tokens per request", "每个请求的 token 数", PIRATE).reasons


def test_a_latin_unit_is_licensed_for_the_line_that_names_the_figure_a_ruled_header_names():
    """#550 settled which lines keep the unit, and the licence is read from the rows that rule it.

    `token` cannot be a locale-wide keep: it names a metered figure (`Total tokens`) and a credential
    (`Agent tokens`), and one list can hold only one of those senses. The answer is per line — the unit stays
    where the line **names a figure a Latin header names**, because that is the word the reader is looking at
    in the column above the tooltip. That ruling is already the guide's data (输入 Tokens, 输出 Tokens,
    总计 Tokens), so the licence is read from *Ruled entries* rather than from a second list that would drift
    from the first: a tooltip that says "completion tokens" keeps `Tokens`, and the 64 corpus ids that name a
    token without naming a ruled header say 令牌.
    """
    priced = "Dollars per million completion tokens for this model on this server."
    assert not author.check_pair(priced, "该模型在此服务器上每百万输出 Token 的费用。", ZH, msgid=priced).reasons
    combined = ("Prompt plus completion tokens. The cached slice is already inside the prompt total, so "
                "nothing is counted twice.")
    assert not author.check_pair(combined, "输入 Tokens 加输出 Tokens。缓存部分已包含在输入总量内，因此不会重复计数。",
                                 ZH, msgid=combined).reasons
    # The header itself, answered as the guide rules it, and the singular the English happened to write: the
    # licence is about the unit, not the number of it or the case the row spelled it in.
    assert not author.check_pair("Total tokens", "总计 Tokens", ZH, msgid="Total tokens").reasons
    assert not author.check_pair("Time to first token", "首个 Token 时间", ZH, msgid="Time to first token").reasons
    # And the licence is *this line's*: a line that names no ruled figure gets nothing from the header rows.
    reasons = author.check_pair("How many tokens this key has routed.", "此密钥已路由的 token 数。", ZH,
                                msgid="How many tokens this key has routed.").reasons
    assert any("`token`" in one for one in reasons), reasons


def test_a_figure_the_page_prints_through_a_placeholder_carries_its_unit_too():
    """`in the last %(hours)s h` renders as `in the last 24 h`: the copy has no digit, the page does.

    The first `zh-Hans` author run (#558) hit this on 17 ids. *figure or instant* rules a figure's unit Latin
    glued or spaced (`512MB`, `24 h`, `120 ms`), and the guide's own accepted answer for the window sentence
    keeps `h` — but the pattern behind that ruling matched digits, and catalog copy holds a placeholder where
    the page will hold a number. So one id was accepted by name and its siblings were refused for the same
    printed figure: the strict rule read `h` as an English word left standing. Matching the placeholder form is
    what makes the ruling say one thing. The licence stays the one-to-three letters a **symbol** is, so it
    cannot swallow the prose that follows a placeholder — the tokens a placeholder counts still say 令牌.
    """
    guide = terminology.guide_for("zh-Hans")
    window = "Needs %(need)s served requests in the last %(hours)s h before it is worth showing."
    answer = "要先有 %(need)s 个已服务的请求，最近 %(hours)s h 的数据才值得显示。"
    assert author.latin_not_declared(window, answer, guide, guide.keeps_for(None)) == ()
    assert not author.check_pair(window, answer, ZH, msgid=window).reasons
    # The digit form the pattern has always matched, and the spaced unit beside a Jinja expression.
    assert author.latin_not_declared("covers the last 24 h", "最近 24 h", guide, guide.keeps_for(None)) == ()
    assert author.latin_not_declared("covers the last {{ hours }} h", "最近 {{ hours }} h", guide,
                                     guide.keeps_for(None)) == ()
    # A *word* after a placeholder is the page speaking, not a unit: the licence stops at three letters.
    assert author.latin_not_declared("at least %(tokens)s tokens", "至少 %(tokens)s tokens", guide,
                                     guide.keeps_for(None)) == ("tokens",)


def test_a_declared_name_covers_the_string_the_reader_pastes_not_the_halves_of_it():
    """`slug-id` and `zh-Hans` are one string each, and a word extractor sees two.

    The strict rule reads words, so a declared name with a hyphen in it would license its first half and
    refuse its second — which asks a correct answer to translate part of a string it wrote correctly. So a
    declared name is measured as a span where it sits, exactly as the *Kept shapes* rules are, and the picker's
    own tags and language names (#540) join the same list from the product's data.
    """
    guide = terminology.guide_for("zh-Hans")
    assert author.latin_not_declared("Roll a slug", "生成 slug-id？", guide, frozenset({"slug-id"})) == ()
    assert author.latin_not_declared("Roll a slug", "生成 slug-id？", guide, frozenset()) == ("slug", "id")
    # A tag the picker itself offers needs nothing in a brief to be allowed, and the product's own two-word
    # name is one entry in the keep list rather than two words a half-translated answer may split.
    assert author.latin_not_declared("Switch language", "切换语言：pir", guide, frozenset()) == ()
    assert not author.check_pair("buncha.ai is a reverse proxy", "buncha.ai 是反向代理", ZH,
                                 msgid="buncha.ai is a reverse proxy").reasons


def test_a_committed_pair_is_checked_by_the_same_code_as_a_model_answer():
    """`check_pair` is the reason a shipped file cannot drift from the rules that gated it.

    The hole this closes is a *span whose contents moved*: `<code>fastest</code>` printed under the
    column that means cheapest. Tag count and tag order are both perfect, so no marker-level check can
    see it, and an answer that had already been restored into a catalog looked like a translation.
    """
    assert not author.check_pair("Strategy: <code>fastest</code>", "Yer strategy: <code>fastest</code>",
                                 PIRATE).reasons
    reasons = author.check_pair("Strategy: <code>fastest</code>",
                               "Strategy: <code>cheapest</code>", PIRATE).reasons
    assert any("markup the line never had" in one for one in reasons)
    assert any("protected spans lost" in one for one in reasons)


def test_a_committed_pair_still_refuses_a_keep_term_it_never_had():
    """The direction the four hand-copied guards were missing, so the shipped file proves it too."""
    reasons = author.check_pair("Tokens", "Tok/s, arrr", PIRATE).reasons
    assert any("never used" in one and "Tok/s" in one for one in reasons)


def test_a_plural_pair_that_only_differs_by_flourish_is_named():
    """The rule the catalog guard reuses, stated once so both callers get the same wording.

    What the singular form is caught doing is holding the English *plural word* — the shape a model
    falls into when it decorates both halves instead of declining one of them.
    """
    pair = ("1 hull in these waters", "1 hulls in these waters")
    why = author.plural_mismatch(pair, ("1 hulls in these waters, arrr",
                                        "1 hulls in these waters, matey"))
    assert why and "hulls" in why
    assert not author.plural_mismatch(pair, ("one hull in these waters",
                                             "1 hulls in these waters"))


# --- one run of the machinery, against an injected endpoint ----------------------------------------

def _batch(*texts: str) -> list[author.Line]:
    """A unit's lines, in the shape `pack` builds them."""
    return _lines(*texts, unit=texts[0])


def test_a_batch_refused_on_the_first_ask_is_asked_again_with_the_reason():
    endpoint = _Endpoint([
        "1. Servers\n2. Keys",  # both came back as their own English
        "1. Ye Olde Servers\n2. Yer keys",
    ])
    accepted, reasons, _tried, _asked = author.author_lines(
        _batch("Servers", "Keys"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == ["Ye Olde Servers", "Yer keys"]
    assert reasons == [(), ()]
    assert len(endpoint.requests) == 2
    retry = endpoint.requests[1]["body"]["messages"][1]["content"]
    assert "rejected" in retry and "English unchanged" in retry


def test_the_retry_asks_only_for_the_lines_that_failed():
    """A batch of sixteen must not re-translate fifteen good lines because one came back wrong."""
    endpoint = _Endpoint(["1. Servers\n2. Yer keys", "1. Ye Olde Servers"])
    accepted, _reasons, _tried, _asked = author.author_lines(
        _batch("Servers", "Keys"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == ["Ye Olde Servers", "Yer keys"]
    assert len(endpoint.requests) == 2
    retry = endpoint.requests[1]["body"]["messages"][1]["content"]
    assert "Keys" not in retry, "the retry is the refused lines, not the batch again"
    assert retry.count("1.") == 1


def test_a_line_that_fails_every_attempt_is_left_out_rather_than_written_anyway():
    """A refused entry costs a locale one blank string; a bad one costs a page."""
    endpoint = _Endpoint(["1. Servers"] * author.ATTEMPTS)
    accepted, reasons, _tried, _asked = author.author_lines(
        _batch("Servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == [None]
    assert any("English unchanged" in one for one in reasons[0])
    assert len(endpoint.requests) == author.ATTEMPTS


def test_a_retry_asks_the_refused_line_again_at_a_warmer_sampler():
    """The second ask has to be a different question, or it is the same failure asked three times.

    The entries that refuse every attempt are nearly always an echo the model repeats into itself: it
    copies the line, is told the copy is a copy, and copies it again. The feedback line names the failure
    and has not been enough on its own, so the retry also moves the sampler.
    """
    refused = "1. Servers, arrr"
    settled = "1. Ye Olde Servers"
    endpoint = _Endpoint([refused, settled])
    accepted, _reasons, _tried, asked = author.author_lines(
        _batch("Servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == ["Ye Olde Servers"]
    temperatures = [one["body"]["temperature"] for one in endpoint.requests]
    assert len(temperatures) == asked == 2, "the retry happened"
    assert temperatures[1] > temperatures[0], f"the retry asked at {temperatures[1]} after {temperatures[0]}"


def test_a_refusal_from_the_endpoint_is_retried_and_then_reported():
    """A 503 from a loaded router is an ordinary part of a run, not a crash and not a written entry."""
    endpoint = _Endpoint([_Response(503, text="queue_full") for _ in range(author.ATTEMPTS)])
    accepted, reasons, _tried, _asked = author.author_lines(
        _batch("Servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == [None]
    assert "503" in reasons[0][0]
    assert _tried == [None], "the endpoint answered nothing, so there is no text to record for it"


def test_a_refusal_records_the_text_the_model_actually_wrote():
    """#562: a reason that quotes a word is unreadable without the answer it quotes.

    The real case is `均值` against `平均值`: 31 refusals said "the guide rules a different word for what
    this line says: 均值 (say 平均)", and only the candidate says whether the model wrote the ruled-out
    word or was caught by a substring of it. That difference decided whether #558's fix belonged in
    `scripts/locale/terminology.py` or in `docs/terminology.md`, and answering it cost a probe run
    because nothing the original run produced carried the string.
    """
    endpoint = _Endpoint(["1. Servers"] * author.ATTEMPTS)
    accepted, reasons, tried, _asked = author.author_lines(
        _batch("Servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert accepted == [None] and reasons[0]
    assert tried == ["Servers"], "the refusal has to carry the rejected answer itself"


def test_a_plural_pair_refused_as_a_pair_records_both_forms():
    """The two checks that need both forms at once refuse a *pair*, so both texts are the evidence.

    The candidate is the last answer a line got, accepted or not: this pair passes every per-line check
    and is un-accepted afterwards for the shape of the pair, which is the one way a refusal could end up
    quoting nothing while the model wrote two things.
    """
    pair = _batch("%(count)s model here.", "%(count)s models here.")
    identical = "1. [[P0]] hull in these waters\n2. [[P0]] hull in these waters"
    endpoint = _Endpoint([identical] * author.ATTEMPTS)
    accepted, reasons, tried, _asked = author.author_lines(
        pair, brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        timeout=5.0, client=endpoint,
    )
    assert accepted[0] is None and accepted[1] is None
    assert all(reasons[index] for index in (0, 1)), "both forms carry the reason the pair was refused"
    assert tried == ["%(count)s hull in these waters", "%(count)s hull in these waters"], (
        "a pair refused for being one sentence twice has to show the two halves"
    )


def test_a_recorded_candidate_carries_the_markers_back_as_text():
    """The candidate is the restored string, not the marker-shaped answer the model was sent back.

    Quoting `[[P0]] hulls` would make every real refusal unreadable, which is the shape the `zh-Hans`
    refusals had to be reconstructed from. A line whose markers came back wrong has no restored form, and
    there the raw answer is recorded instead: it is the only honest record of what happened.
    """
    endpoint = _Endpoint(["1. [[P0]] servers"] * author.ATTEMPTS)  # markers carried, wording is English
    _accepted, reasons, tried, _asked = author.author_lines(
        _batch("%(n)s servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=endpoint,
    )
    assert reasons[0] and _accepted == [None], "the answer is refused, so this is a refusal being recorded"
    assert tried == ["%(n)s servers"], "the placeholder is back in the recorded text"

    broken = _Endpoint(["1. the hulls in these waters"] * author.ATTEMPTS)  # the marker is gone
    _accepted, reasons, tried, _asked = author.author_lines(
        _batch("%(n)s servers"), brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x",
        model="gemma-test", timeout=5.0, client=broken,
    )
    assert any("markers" in one for one in reasons[0])
    assert tried == ["the hulls in these waters"], "no restore exists, so what was written is quoted"


def test_a_plural_pair_whose_singular_wears_the_plural_english_word_is_asked_again():
    """`… models …, matey` for the *singular* form passes every other check and still prints `1 models`.

    The rule reads the English pair, not the translation's taste: the word the English adds *only* in its
    plural form may not appear in the translation of the singular. For a locale whose plural is not an
    `-s`, that English word never shows up in its own translation and the rule says nothing.

    The two forms have to come back accepted together for this to be the reason they are refused, so the
    plural form here is properly re-worded — a flavour tail on it is now refused as English-plus-decoration
    (`flourish_tail`), and a pair split between one accepted and one refused is not a plural pair any more.
    """
    pair = _batch("%(count)s model here.", "%(count)s models here.")
    decorated = "1. [[P0]] models in these waters, matey\n2. [[P0]] hulls in these waters"
    proper = "1. [[P0]] hull in these waters\n2. [[P0]] hulls in these waters"
    endpoint = _Endpoint([decorated, proper])
    accepted, reasons, _tried, _asked = author.author_lines(
        pair, brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        timeout=5.0, client=endpoint,
    )
    assert accepted == ["%(count)s hull in these waters", "%(count)s hulls in these waters"]
    assert all(reasons for _one in reasons[:2]), "a pair refused for its plural says so"
    assert len(endpoint.requests) == 2
    retry = endpoint.requests[1]["body"]["messages"][1]["content"]
    assert "flourish" in retry and "models" in retry


def test_a_plural_pair_that_came_back_identical_is_asked_again():
    """The one check that needs both forms at once, and it is a live case, not a theoretical one.

    Nine of this corpus's eleven plural pairs put `%(count)s` in **both** forms, so a model that answers
    the singular and the plural with one sentence passes every per-line check and still leaves a locale
    that says `1 model` and `5 model`. `%(n)s`-only pairs cannot do this — the plural's marker makes the
    two restored strings differ — which is exactly why the rule has to look at the pair.
    """
    pair = _batch("%(count)s model · %(priced)s priced", "%(count)s models · %(priced)s priced")
    same = "1. [[P0]] model · [[P1]] plunder\n2. [[P0]] model · [[P1]] plunder"
    counted = "1. [[P0]] hull · [[P1]] plunder\n2. [[P0]] hulls · [[P1]] plunder"
    endpoint = _Endpoint([same, counted])
    accepted, reasons, _tried, _asked = author.author_lines(
        pair, brief=PIRATE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        timeout=5.0, client=endpoint,
    )
    assert accepted == ["%(count)s hull · %(priced)s plunder", "%(count)s hulls · %(priced)s plunder"]
    assert reasons == [(), ()], "a pair that settled is not reported as refused"
    assert len(endpoint.requests) == 2
    retry = endpoint.requests[1]["body"]["messages"][1]["content"]
    assert "same sentence" in retry


# --- the catalog side -------------------------------------------------------------------------------

def _pot(*ids: str | tuple[str, str]) -> Catalog:
    pot = Catalog(project="buncha-ai", version="test")
    for one in ids:
        pot.add(one)
    return pot


@pytest.fixture
def locale_dir(tmp_path, monkeypatch):
    """A locale tree and a cache dir that are not the repo's, so a test cannot write either.

    `i18n.LOCALE_DIR` is patched because `catalog_path` reads it, and `author.CACHE_DIR` because the
    cache lives in the repo otherwise — a test that wrote it would poison the real run's resumability.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    monkeypatch.setattr(author, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(
        author.extract_mod,
        "extract",
        lambda: _pot("Servers", "Keys", ("1 server", "%(n)s servers")),
    )
    return tmp_path


def _catalog(locale: str) -> Catalog:
    with (i18n.catalog_path(locale)).open("rb") as handle:
        # Babel's `locale=` argument takes a Babel tag, and `zh-Hans` is the product's BCP 47 tag: pass
        # the translated one (#540) or `Locale()` rejects the script subtag.
        return read_po(handle, locale=i18n.babel_tag(locale))


def test_an_id_the_guide_already_answers_is_written_from_the_guide(locale_dir, monkeypatch):
    """A *Ruled entries* row is the answer: those ids never reach a batch, and never come back blank.

    `check_pair` refuses every wording but the guide's for such an id, so asking the model for it is a
    coin-toss against a ruling the prompt shows it. `ready` → 就绪 was refused on all four `zh-Hans` runs —
    the model answered 已就绪 or 可用 each time — and each refusal left the entry empty on a page whose
    wording was settled when the row was written (#558).
    """
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Servers", "ready"))
    endpoint = _Endpoint(["1. 伺服器\n2. 已就绪"])  # both wrong for this locale, and neither is asked
    report = author.author_catalog(
        i18n.ZH_HANS_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert endpoint.requests == [], "a ruled id was sent to the model anyway"
    assert (report.from_guide, report.translated, report.calls, report.refused) == (2, 0, 0, [])
    strings = {msg.id: msg.string for msg in _catalog(i18n.ZH_HANS_LOCALE) if msg.id}
    assert strings["Servers"] == "服务器"
    assert strings["ready"] == "就绪"
    # A ruled answer is derived from the table every run, so it does not take cache space an authored
    # answer needs: the cache holds what a model said, and `_still_accepted` is its judge.
    assert report.from_cache == 0


def test_a_run_translates_the_blank_entries_and_writes_the_catalog(locale_dir):
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert (report.translated, report.from_cache, report.settled, report.refused) == (3, 0, 0, [])
    strings = {msg.id: msg.string for msg in _catalog(i18n.PSEUDO_LOCALE) if msg.id}
    assert strings["Servers"] == "Ye Olde Servers"
    assert strings[("1 server", "%(n)s servers")] == ("1 hull", "%(n)s hulls")
    # The header says who authored the file, so nobody hand-edits something the next run rewrites.
    assert "scripts/locale/author.py" in _catalog(i18n.PSEUDO_LOCALE).header_comment


def test_an_author_run_leaves_the_header_date_at_the_constant(locale_dir):
    """#794: `author` writes the same bytes as `sync`, so it must not restamp the header.

    #789 made `POT-Creation-Date` a constant for one reason: a field two branches cannot agree on is a
    conflict with no content in it. That held while `sync` was the only writer. The documented rebase
    recipe is `sync` then `author`, though, and Babel copies the freshly extracted template's clock into
    the catalog on `update()`, so the recipe's last writer restamped all three catalogs with the wall
    clock and every branch that followed the recipe pushed a date nobody measured. #758 and #759 were
    refused three times over that one line, and each refusal looked like carelessness rather than a
    defect in the tool.

    The assertion is on the bytes rather than on `catalog.creation_date`, because the bytes are what
    two branches diff: a value Babel happens to render another way would still conflict.
    """
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert report.translated == 3  # the run really wrote the file
    text = (i18n.catalog_path(i18n.PSEUDO_LOCALE)).read_text(encoding="utf-8")
    assert '"POT-Creation-Date: 1970-01-01 00:00+0000\\n"' in text
    # The same constant `sync` writes, read rather than duplicated: two writers agreeing by copying a
    # literal is two literals that can drift.
    assert _catalog(i18n.PSEUDO_LOCALE).creation_date == sync.CATALOG_CREATION_DATE


def test_the_run_counts_every_completion_it_asked_for_not_only_the_batches(locale_dir):
    """A batch that failed once and settled on the retry is two calls, and the report says two.

    The number a reader uses to judge what a full-corpus run cost the endpoint. Counting batches
    instead — which is what this did — reads as though a run never retried, at the exact moment a
    loaded fleet is the reason it did.
    """
    endpoint = _Endpoint([
        "1. Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls",  # line 1 came back as its English
        "1. Ye Olde Servers",  # the retry is the one refused line, not the batch again
    ])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert report.translated == 3
    assert report.calls == len(endpoint.requests) == 2, "one batch, asked twice"


def test_a_second_run_under_the_same_brief_answers_from_the_cache_without_a_call(locale_dir):
    """`--reauthor` after a run is the shape of a resumed run: the work is there, the asks are not."""
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0, client=endpoint)
    calls = len(endpoint.requests)
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="gemma-test", batch=16, timeout=5.0, client=endpoint,
                                   reauthor=True)
    assert len(endpoint.requests) == calls, "the cache exists so a resumed run pays for nothing"
    assert report.from_cache == 3 and report.translated == 0


def test_a_plain_run_never_rewrites_what_the_last_one_wrote(locale_dir):
    """`sync` then `author` is the daily loop, so an ordinary run must ask for nothing it already has."""
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0, client=endpoint)
    calls = len(endpoint.requests)
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="gemma-test", batch=16, timeout=5.0, client=endpoint)
    assert len(endpoint.requests) == calls
    assert (report.translated, report.from_cache) == (0, 0)
    assert report.settled == 3


def test_a_cached_answer_under_a_different_model_is_not_an_answer(locale_dir):
    """A translation this model never gave cannot be reused as an answer from it."""
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0,
                          client=_Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"]))
    second = _Endpoint(["1. Ahoy servers\n2. Yer keys, matey\n3. 1 hull\n4. [[P0]] hulls"])
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="some-other-model", batch=16, timeout=5.0, client=second,
                                   reauthor=True)
    assert report.from_cache == 0 and report.translated == 3


def test_a_cached_answer_under_a_different_brief_is_not_an_answer(locale_dir):
    """The cache keys on the style brief too, so changing Pirate's voice cannot be papered over.

    A stale hit here is a silent style regression: the file says it was authored under today's brief and
    most of it was not. Re-translating is cheaper than detecting that after the fact.
    """
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0,
                          client=_Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"]))
    path = author.cache_path(i18n.PSEUDO_LOCALE)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["brief"] = "a-brief-nobody-wrote-anymore"
    path.write_text(json.dumps(payload), encoding="utf-8")
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="gemma-test", batch=16, timeout=5.0,
                                   client=_Endpoint(["1. Ahoy servers\n2. Yer keys, matey\n3. 1 hull\n4. [[P0]] hulls"]),
                                   reauthor=True)
    assert report.from_cache == 0 and report.translated == 3


def test_a_cached_answer_the_current_checks_never_accepted_is_not_an_answer(locale_dir):
    """The cache keys on the checks as well as the ask.

    A run after a rule change would otherwise write answers straight from the cache that the new rule
    exists to refuse — a catalog reporting 100 % under checks it never passed, which is the same lie
    #388 found in the exemption list. `RULES_VERSION` is bumped when a check changes; this is the guard
    that makes the bump mean something.
    """
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0,
                          client=_Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"]))
    path = author.cache_path(i18n.PSEUDO_LOCALE)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rules"] = "checks-from-before-the-rule"
    path.write_text(json.dumps(payload), encoding="utf-8")
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="gemma-test", batch=16, timeout=5.0,
                                   client=_Endpoint(["1. Ahoy servers\n2. Yer keys, matey\n3. 1 hull\n4. [[P0]] hulls"]),
                                   reauthor=True)
    assert report.from_cache == 0 and report.translated == 3


def test_a_cached_answer_the_current_checks_refuse_is_asked_again(locale_dir):
    """The judge decides whether a stored answer is an answer, not only the stamp on the file.

    A rule added after a run must not be bypassed by text that arrived before it. The poison here is the
    shape the first full corpus run actually produced — `Tok/s` where the English said a count — which no
    check refused until the run had already written it and cached it too.
    """
    author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                          model="gemma-test", batch=16, timeout=5.0,
                          client=_Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"]))
    path = author.cache_path(i18n.PSEUDO_LOCALE)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["entries"]["Keys"]["out"] = ["Tok/s, arrr"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    second = _Endpoint(["1. Yer own keys"])
    report = author.author_catalog(i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x",
                                   model="gemma-test", batch=16, timeout=5.0, client=second,
                                   reauthor=True)
    assert report.translated == 1 and report.from_cache == 2
    assert len(second.requests) == 1, "only the poisoned answer is re-asked"
    strings = {msg.id: msg.string for msg in _catalog(i18n.PSEUDO_LOCALE) if msg.id}
    assert strings["Keys"] == "Yer own keys"


def test_a_settled_entry_is_left_alone_and_a_fuzzy_one_is_authored_again(locale_dir):
    """Re-running after new strings must not destroy a translation somebody else wrote (#353).

    #565 made the rule provenance-aware. The marker says whether this tool or a person wrote an entry,
    and only the tool's own is re-authored: a settled one whose stored answer today's checks still pass
    is left alone, and so is anything unmarked, because a person's entry is theirs to confirm. The
    fuzzy flag on a person's entry is *their* note to act on, not the tool's licence to overwrite — the
    fuzzy entries this rule now leaves are the cost of that, and it is the ruling's (#565, comment
    23262 decision 3), not a regression.
    """
    existing = Catalog(locale=i18n.PSEUDO_LOCALE)
    existing.add("Servers", "Ye Olde Servers")  # settled, unmarked: a person's, left alone
    existing.add("Keys", "Yer keys", flags=["fuzzy"])  # fuzzy, unmarked: a person's, left for them
    existing.add("Dashboard")  # blank: nobody has written this
    existing.add("Models", "Aye, models", flags=["fuzzy"],
                 user_comments=[author.AUTHOR_MARKER])  # the tool's own fuzzy guess: re-authored
    units = author.units_to_author(existing, brief=PIRATE, reauthor=False, only=None)
    assert [unit.key for unit in units] == ["Dashboard", "Models"]
    assert [unit.key for unit in author.units_to_author(existing, brief=PIRATE, reauthor=True, only=None)] == [
        "Models",
    ], "--reauthor re-authors what the tool marked, and only that"
    assert not (locale_dir / i18n.PSEUDO_LOCALE).exists(), (
        "choosing what to author is not a write; the author had no business touching the catalog"
    )


def test_a_settled_entry_the_tool_wrote_is_asked_again_when_today_s_checks_refuse_it():
    """#565's measured gap: a tool-authored answer a new check now refuses must not survive the run.

    19 `zh-Hans` answers the quote rule refused sat in the catalog through two later runs and twelve
    minutes of model time, because `units_to_author` skipped every entry with a `msgstr` and the stored
    form was never re-judged. "Settled" now means *translated and passing*: an entry the tool wrote
    whose stored form fails today's `check_pair` is selected, so the next run asks for it.
    """
    existing = Catalog(locale=i18n.PSEUDO_LOCALE)
    existing.add("Servers", "Servers", user_comments=[author.AUTHOR_MARKER])  # marked, settled, copy-through fails
    assert not author.check_pair("Servers", "Servers", PIRATE, msgid="Servers").ok, (
        "the stored pair must be a failure for this test to mean anything"
    )
    units = author.units_to_author(existing, brief=PIRATE, reauthor=False, only=None)
    assert [unit.key for unit in units] == ["Servers"]


def test_a_fuzzy_entry_nobody_marked_is_left_for_its_person():
    """Babel carried a person's translation across moved English; the fuzzy flag is theirs to confirm.

    Before #565 every fuzzy entry was re-authored, which overwrote a person's work on the strength of a
    flag Babel set, not a person. The marker is the gate now: unmarked and fuzzy is a person's entry,
    and the run leaves it for them.
    """
    existing = Catalog(locale=i18n.PSEUDO_LOCALE)
    existing.add("Keys", "Yer keys", flags=["fuzzy"])
    assert author.units_to_author(existing, brief=PIRATE, reauthor=False, only=None) == []


def test_reauthor_re_authors_only_what_the_tool_marked():
    """`--reauthor` is the flavour pass (#388), and it may not touch what a person wrote.

    The hand-written landing page copy is unmarked by hand, so a `--reauthor` run passes over it.
    Selecting everything — the old reading — would overwrite it and stamp the tool's marker on a
    sentence a person wrote, mis-claiming its provenance in the one file that records it.
    """
    existing = Catalog(locale=i18n.PSEUDO_LOCALE)
    existing.add("Servers", "Ye Olde Servers", user_comments=[author.AUTHOR_MARKER])
    existing.add("Dashboard", "Ahoy Dashboard")  # unmarked: a person's, survives the pass
    units = author.units_to_author(existing, brief=PIRATE, reauthor=True, only=None)
    assert [unit.key for unit in units] == ["Servers"]


def test_the_scan_flags_a_person_s_stale_answer_and_only_that():
    """The scan is the other half of #565: flag what the run will not ask for.

    A settled, unmarked entry whose stored answer today's checks refuse is a person's work that has gone
    stale under a rule change. The run does not replace it — it flags it fuzzy and leaves it — so it
    stops counting as settled and a person sees it. Blank, already-fuzzy, marked and passing entries are
    not the scan's.
    """
    catalog = Catalog(locale=i18n.PSEUDO_LOCALE)
    catalog.add("Servers", "Servers")  # unmarked, settled, failing -> flagged
    catalog.add("Keys", "Yer keys")  # unmarked, settled, passing -> untouched
    catalog.add("Dashboard")  # blank -> untouched
    catalog.add("Model", "A model, arrr", flags=["fuzzy"])  # already fuzzy -> untouched
    catalog.add("Logout", "Logout", user_comments=[author.AUTHOR_MARKER])  # marked + failing: the run asks, the scan does not flag
    assert author.flag_stale_answers(catalog, brief=PIRATE, only=None) == 1
    assert catalog.get("Servers").fuzzy
    assert not catalog.get("Keys").fuzzy
    assert not catalog.get("Dashboard").fuzzy
    assert catalog.get("Model").fuzzy, "was already fuzzy; the scan did not touch it"
    assert not catalog.get("Logout").fuzzy, "a marked entry is the run's to re-ask, not the scan's to flag"

    # `only` narrows the scan the way it narrows the ask.
    narrowed = Catalog(locale=i18n.PSEUDO_LOCALE)
    narrowed.add("Servers", "Servers")
    narrowed.add("Server keys", "Server keys")
    assert author.flag_stale_answers(narrowed, brief=PIRATE, only="keys") == 1
    assert not narrowed.get("Servers").fuzzy
    assert narrowed.get("Server keys").fuzzy


def test_a_new_plural_is_on_the_todo_list_even_though_babel_fills_it():
    """A brand-new plural carries `("", "")`, and a tuple of two empty strings is **truthy**.

    `i18n.is_translated` was written against exactly this trap (#353 follow-up): read the container and
    the entry looks finished, so a plain run skips it and the page ships a hole until someone remembers
    to pass a flag. The author's `--reauthor` is for entries a person settled, and an empty one is
    nobody's work.
    """
    merged = Catalog(locale=i18n.PSEUDO_LOCALE)
    merged.update(_pot(("last %(n)s hour", "last %(n)s hours")))
    fresh = merged.get(("last %(n)s hour", "last %(n)s hours"))
    assert fresh.string == ("", ""), "Babel changed the shape this guard is written against"
    assert [unit.forms for unit in author.units_to_author(merged, brief=PIRATE, reauthor=False, only=None)] == [
        ("last %(n)s hour", "last %(n)s hours")
    ]


def test_a_locale_with_one_plural_form_is_asked_once_per_plural_site() -> None:
    """#539: one form means one line asked, so the numbered answer cannot be asked to supply two.

    Chinese has a single plural form (#533's decision 1). Asking a one-form locale both halves of
    `%(count)s model` and `%(count)s models` invites two identical answers, and the check that refuses
    identical forms — `plural_mismatch`, which is what stops Pirate printing `1 models` for a count of one
    — is a two-form rule with nothing to compare in a one-form catalog. The count still reaches the page:
    `%(count)s` lives inside the one string.
    """
    merged = Catalog(locale=i18n.babel_tag("zh-Hans"))
    merged.update(_pot(("last %(n)s hour", "last %(n)s hours"), "Server"))
    assert merged.num_plurals == 1

    units = author.units_to_author(merged, brief=PIRATE, reauthor=False, only=None)
    assert [unit.forms for unit in units] == [("last %(n)s hour",), ("Server",)]
    # One line per unit, so the batch's numbering is the answer's numbering.
    assert len(author.pack(units, count=16, chars=6000)[0]) == 2

    # Pirate is two-form and keeps both halves of the ask; this is a locale rule, not a shortcut.
    pirate = Catalog(locale=i18n.PSEUDO_LOCALE)
    pirate.update(_pot(("last %(n)s hour", "last %(n)s hours")))
    assert [unit.forms for unit in author.units_to_author(pirate, brief=PIRATE, reauthor=False, only=None)] == [
        ("last %(n)s hour", "last %(n)s hours")
    ]


def test_a_one_form_entry_is_written_whole_and_not_as_its_first_character() -> None:
    """A plural id always gets a tuple, even when there is only one form to put in it.

    Babel's writer iterates `message.string` when the id is a plural pair, so a bare string becomes
    `msgstr[0] "个"` — one character of the answer, on the page, in a catalog that reports itself complete.
    That is a silent corruption in the direction nothing checks: the entry is non-empty, coverage says
    100 %, and the copy is wrong. So the shape is asserted on the bytes a run writes and on what reading
    them back yields.
    """
    catalog = Catalog(locale=i18n.babel_tag("zh-Hans"))
    merged = _pot(("last %(n)s hour", "last %(n)s hours"))
    catalog.update(merged)
    unit = author.Unit(msgid=("last %(n)s hour", "last %(n)s hours"), forms=("最近 %(n)s 小时",))

    author._apply(catalog, unit, unit.forms)
    out = BytesIO()
    write_po(out, catalog)
    written = out.getvalue().decode("utf-8")

    assert "msgstr[0] " in written, "a plural entry must be written as an indexed form"
    assert "msgstr[1]" not in written, "a one-form catalog must not carry a phantom second form"
    assert "%(n)s" in written, "the count placeholder survives the write"

    again = read_po(BytesIO(out.getvalue()), locale=i18n.babel_tag("zh-Hans"))
    entry = again.get(("last %(n)s hour", "last %(n)s hours"))
    assert entry.string == ("最近 %(n)s 小时",), entry.string
    assert i18n.is_translated(entry)


def test_only_the_entries_asked_for_are_considered(locale_dir):
    """`--only` is how a refusal is re-run without paying for the whole catalog again.

    It takes a list as well as one string, because the usual reason to re-ask is a check that just named
    several entries, and a guard's output should go back to the author in one pass rather than one.
    """
    existing = Catalog(locale=i18n.PSEUDO_LOCALE)
    existing.add("Servers", "Ye Olde Servers", user_comments=[author.AUTHOR_MARKER])
    existing.add("Server keys", "Yer keys", user_comments=[author.AUTHOR_MARKER])
    existing.add("Latest 100 requests.", "Latest 100 requests, arrr", user_comments=[author.AUTHOR_MARKER])
    assert [unit.key for unit in author.units_to_author(existing, brief=PIRATE, reauthor=True, only="keys")] == [
        "Server keys"
    ]
    asked = author.units_to_author(existing, brief=PIRATE, reauthor=True, only=["Server keys", "Latest 100"])
    assert [unit.key for unit in asked] == ["Server keys", "Latest 100 requests."]
    # An empty filter is no filter: every entry is on the list, in the catalog's own order.
    assert [unit.key for unit in author.units_to_author(existing, brief=PIRATE, reauthor=True, only=[])] == [
        "Servers",
        "Server keys",
        "Latest 100 requests.",
    ]


def test_a_locale_with_no_brief_is_refused_before_anything_is_asked(locale_dir):
    """A model with no brief invents a register, which is worse than English, so the run refuses."""
    with pytest.raises(author.AuthorError, match="no style brief"):
        author.author_catalog("de", base_url="http://endpoint", api_key="sk-lr-x",
                              model="gemma-test", timeout=5.0, client=_Endpoint([]))


def test_a_refused_entry_is_counted_as_carried_not_as_done(locale_dir, capsys):
    """Coverage cannot tell an entry this run authored from one it merely left standing.

    A refused entry keeps the text it already had, so the catalog still reads complete — which is how a
    file can claim 100 % while holding translations no current check ever accepted. The run's own line
    has to carry the distinction.
    """
    endpoint = _Endpoint([
        "1. Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls",  # line 1 stays English
        "1. Servers",  # and again, on the retry that asks for that line alone
        "1. Servers",
    ])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert (report.translated, report.from_cache, len(report.refused)) == (2, 0, 1)
    report.show()
    assert "1 refused and kept what they had" in capsys.readouterr().out


def test_a_run_that_refused_an_entry_leaves_it_untouched_and_says_so(locale_dir):
    """Nothing a locale lacks costs as much as a locale that ships a broken string."""
    refused = "1. Servers\n2. Keys\n3. 1 server\n4. %(n)s servers"
    endpoint = _Endpoint([refused, refused, refused])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert report.translated == 0
    assert {one.msgid for one in report.refused} == {"Servers", "Keys", "1 server"}
    assert all(one.reasons for one in report.refused), "a refusal has to say why"
    strings = {msg.id: msg.string for msg in _catalog(i18n.PSEUDO_LOCALE) if msg.id}
    assert strings["Servers"] == ""
    assert not author.load_cache(i18n.PSEUDO_LOCALE, model="gemma-test", brief=PIRATE), (
        "a refused entry may not be cached, or the next run would skip it as done"
    )


def test_a_refusal_in_the_log_quotes_the_answer_it_refused(locale_dir, capsys):
    """The log line a run leaves behind has to be enough on its own, with no probe to reconstruct it."""
    endpoint = _Endpoint([
        "1. Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls",  # line 1 stays the English
        "1. Servers",
        "1. Servers",
    ])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert len(report.refused) == 1 and report.refused[0].msgid == "Servers"
    report.show()
    err = capsys.readouterr().err
    assert "refused  'Servers'" in err, err
    assert "wrote  'Servers'" in err, "the reason was printed and the answer that caused it was not"


def test_the_report_table_carries_the_refused_candidate_and_its_reason(locale_dir):
    """`--report` is the file a run is read from, so the refusal has to be in it, not only in the log."""
    out = locale_dir / "run.tsv"
    endpoint = _Endpoint([
        "1. Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls",  # "Servers" stays English
        "1. Servers",
        "1. Servers",
    ])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint, report_path=out,
    )
    assert len(report.refused) == 1
    rows = [one.split("\t") for one in out.read_text(encoding="utf-8").splitlines()]
    assert rows[0] == ["english", "translation", "refused_wrote", "refused_why"]
    refused = [row for row in rows[1:] if row[0] == "Servers"]
    assert refused[0][1] == "", "nothing was written to the catalog for it"
    assert refused[0][2] == "Servers", "the table names what the model wrote"
    assert refused[0][3], "and why it was refused"
    written = [row for row in rows[1:] if row[0] == "Keys"]
    assert written[0][2] == "" and written[0][3] == "", (
        "an entry that was accepted carries no refusal columns"
    )


def test_a_refusal_with_no_answer_says_that_instead_of_quoting_nothing(locale_dir):
    """An endpoint that never answered has no text to quote, and the report says so out loud."""
    refusal = author.Refusal("Servers", ("the endpoint refused: 503 queue_full",))
    assert "(nothing: the endpoint did not answer)" in refusal.describe()
    assert refusal.tried == (), "no candidate is invented for a line the model never wrote"


def test_what_the_tool_wrote_is_marked_and_the_mark_survives_the_next_run(locale_dir, monkeypatch):
    """#565's provenance record: the tool stamps what it writes, and the stamp outlives the merge.

    The marker is a `#` translator comment, not an auto-comment, because `Catalog.update` — the merge
    every run starts from — preserves `user_comments` and drops `auto_comments` on entries it already
    holds. A mark that did not survive the merge would be no mark at all, and the next run would read
    the tool's own entry as a person's and leave a stale answer standing.
    """
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    plural = ("1 server", "%(n)s servers")
    first = _catalog(i18n.PSEUDO_LOCALE)
    for mid in ("Servers", "Keys", plural):
        assert author.AUTHOR_MARKER in first.get(mid).user_comments, (
            f"{mid!r} was written by the tool and carries no mark"
        )

    # A second run over the catalog the first wrote: the new id is asked, the marked ones are not, and
    # their marks are still there afterwards.
    monkeypatch.setattr(
        author.extract_mod, "extract",
        lambda: _pot("Servers", "Keys", ("1 server", "%(n)s servers"), "Dashboard"),
    )
    second = _Endpoint(["1. Ahoy Dashboard"])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=second,
    )
    assert report.translated == 1, "only the new id should have been asked"
    again = _catalog(i18n.PSEUDO_LOCALE)
    for mid in ("Servers", "Keys", plural, "Dashboard"):
        assert author.AUTHOR_MARKER in again.get(mid).user_comments, (
            f"{mid!r} lost its mark across the merge"
        )


def test_a_refused_answer_keeps_the_stored_form_and_flags_it(locale_dir, monkeypatch):
    """A refusal repairs with fuzzy, not replacement (#565 decision 2): the text stays, the flag goes on.

    An entry the run asked for and could not answer keeps what it already had, so a catalog can hold a
    form today's checks refuse. Flagging it is what stops that form from reading as settled work — to a
    person and to the next run — while the text itself is left for someone to fix by hand.
    """
    path = i18n.catalog_path(i18n.PSEUDO_LOCALE)
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Catalog(locale=i18n.PSEUDO_LOCALE)
    seed.add("Servers", "Servers", user_comments=[author.AUTHOR_MARKER])  # the tool's own, now failing
    with path.open("wb") as handle:
        write_po(handle, seed)
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Servers"))
    endpoint = _Endpoint(["1. Servers", "1. Servers", "1. Servers"])  # refuses, three times
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert report.translated == 0 and len(report.refused) == 1
    assert len(endpoint.requests) == 3, "the marked, failing entry should have been asked"
    entry = _catalog(i18n.PSEUDO_LOCALE).get("Servers")
    assert entry.string == "Servers", "a refused answer does not replace the stored form"
    assert entry.fuzzy, "but the stored form is now flagged, not settled"


def test_a_run_flags_a_person_s_stale_entry_instead_of_asking(locale_dir, monkeypatch):
    """The scan half of #565, in a real run: flag the person's stale answer, ask nothing.

    A settled, unmarked entry whose stored form today's checks refuse is a person's work gone stale.
    The run flags it fuzzy and leaves the text for them — it does not ask the model to replace it, and
    it does not silently overwrite it either.
    """
    path = i18n.catalog_path(i18n.PSEUDO_LOCALE)
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Catalog(locale=i18n.PSEUDO_LOCALE)
    seed.add("Servers", "Servers")  # a person's, and the copy-through fails today's checks
    with path.open("wb") as handle:
        write_po(handle, seed)
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Servers"))
    endpoint = _Endpoint([])  # prepared to answer nothing: the run must not ask
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert endpoint.requests == [], "a person's entry is flagged, not re-authored"
    assert report.flagged == 1 and report.translated == 0
    entry = _catalog(i18n.PSEUDO_LOCALE).get("Servers")
    assert entry.fuzzy and entry.string == "Servers", "flagged, text kept"


def test_a_ruled_answer_is_written_without_the_tool_s_marker(locale_dir, monkeypatch):
    """The guide's wording is a person's ruling, so the entry it writes is not claimed as the tool's.

    The marker says "this tool wrote this wording". A *Ruled entries* row is a person's ruling in
    `docs/terminology.md`, and the author carries it into the catalog arithmetically (#558) — the tool
    transcribed it, it did not author it — so it carries no marker, and the next run's provenance rules
    read it as a person's entry to leave alone.
    """
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Model", "ready"))
    endpoint = _Endpoint(["1. 模型"])  # only "Model" is asked; "ready" is ruled
    author.author_catalog(
        i18n.ZH_HANS_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    catalog = _catalog(i18n.ZH_HANS_LOCALE)
    assert catalog.get("ready").string == "就绪"
    assert author.AUTHOR_MARKER not in catalog.get("ready").user_comments, (
        "a ruled answer is a person's wording; the tool must not claim it"
    )
    assert author.AUTHOR_MARKER in catalog.get("Model").user_comments, (
        "the model's own answer is the one that carries the mark"
    )


LONG = "Ye Olde Servers, all hands on deck and all hands below"
SHORT = "Ye Olde Servers"


def _one_entry(*, marked: bool, stored: str = LONG) -> Catalog:
    """A one-entry catalog as it sits in a file, with or without the author marker on its sentence."""
    catalog = Catalog(locale=i18n.PSEUDO_LOCALE)
    comments = [author.AUTHOR_MARKER] if marked else []
    catalog.add("Servers", stored, user_comments=comments)
    return catalog


def _unit() -> author.Unit:
    return author.Unit(msgid="Servers", forms=("Servers",))


def _report() -> author.Report:
    return author.Report(locale=i18n.PSEUDO_LOCALE, model="gemma-test", total=1, settled=0)


def test_the_author_may_shorten_its_own_sentence_and_nobody_else_s(capsys) -> None:
    """#647: the rule is the merge's; what the author does about it turns on who wrote the entry.

    `sync` refuses a whole run when a merge would shorten an entry, because a merge has no business
    re-wording anything. The author's business *is* re-wording, so it refuses one entry and only when
    that entry is not its own: an entry carrying the marker is a sentence this tool wrote and a flavour
    pass is meant to replace, an entry without it is a person's. The tool cannot tell "a person edited
    my sentence" from "my sentence", so the marker is the whole of the distinction and the rule is
    written on the side that keeps a person's wording.
    """
    report = _report()
    assert author._write_entry(_one_entry(marked=True), _unit(), [SHORT], report=report) is True
    assert report.shrank == 1 and not report.refused
    assert "loss" in capsys.readouterr().out, "a shrink that stands is still said out loud"

    mine = _one_entry(marked=False)
    report = _report()
    assert author._write_entry(mine, _unit(), [SHORT], report=report) is False
    assert mine.get("Servers").string == LONG, "the person's sentence stands exactly as it was"
    assert report.shrank == 0, "a loss the guard refused is not counted as a loss the run took"
    assert [one.msgid for one in report.refused] == ["Servers"]
    assert "--allow-loss" in report.refused[0].reasons[0], (
        "a refusal that does not name the way past itself leaves a person guessing"
    )

    # A person's judgement, given once for a whole run: the shorter answer lands, and the count is the
    # line the reader who passed the flag is owed.
    theirs = _one_entry(marked=False)
    report = _report()
    assert author._write_entry(theirs, _unit(), [SHORT], report=report, allow_loss=True) is True
    assert theirs.get("Servers").string == SHORT
    assert report.shrank == 1 and not report.refused

    same = _one_entry(marked=False)
    report = _report()
    assert author._write_entry(same, _unit(), [LONG], report=report) is True
    assert report.shrank == 0, "the same sentence twice is not a loss"
    assert not report.refused

    blank = _one_entry(marked=False, stored="")
    report = _report()
    assert author._write_entry(blank, _unit(), [SHORT], report=report) is True
    assert report.shrank == 0, "a blank getting its first answer is the whole point of a run"


def test_a_move_to_one_plural_form_is_not_read_as_a_loss() -> None:
    """#539's shape change, exempted on purpose: fewer forms is not less translation.

    A locale that moves to `nplurals=1` rewrites every plural entry with one string where there were
    two. Comparing form-for-form would report that as taking translation away from every entry in the
    catalog, and a guard that cries wolf in the one run where it is wrong is a guard that gets a
    `--allow-loss` on the next run too.
    """
    pair = Catalog(locale=i18n.PSEUDO_LOCALE)
    pair.add(("1 server", "%(n)s servers"), ("1 hull", "%(n)s hulls, matey"))
    report = _report()
    unit = author.Unit(msgid=("1 server", "%(n)s servers"), forms=("1 server", "%(n)s servers"))
    assert author._write_entry(pair, unit, ["1 hull, matey"], report=report) is True
    assert report.shrank == 0 and not report.refused


def test_the_author_and_the_merge_refuse_exactly_the_same_shortening() -> None:
    """The two tools asked about one pair of texts, and the answer they give is the same answer.

    #647's ruling is that the guard lives in `scripts/locale/sync.py` so the merge and the author
    cannot answer "is this run taking translation away?" differently. Testing that claim needs one pair
    of texts put in front of both, which is what this does: a shorter answer, an emptied one, a longer
    one, the same one, and a plural that lost its second form. The merge names it or does not; the
    author refuses it or does not; the two columns are the same column.
    """
    cases = [
        (LONG, SHORT, True),
        (LONG, "", True),
        (SHORT, LONG, False),
        (LONG, LONG, False),
        (LONG, LONG + ", and one more clause", False),
        ("", SHORT, False),
    ]
    for stored, candidate, expect_loss in cases:
        before = _one_entry(marked=False, stored=stored)
        after = _one_entry(marked=False, stored=candidate)
        merge = bool(sync.translation_loss(before, after))
        report = _report()
        written = author._write_entry(_one_entry(marked=False, stored=stored), _unit(),
                                      [candidate], report=report)
        assert merge == expect_loss, (stored, candidate)
        assert (not written) == expect_loss, (stored, candidate, report.refused)


def test_a_run_says_what_its_flavour_pass_took_away(locale_dir, monkeypatch, capsys) -> None:
    """The loss line in a real run, and the same line after `--allow-loss`.

    The ruling's second point: the count is printed even once somebody has confirmed the re-authoring,
    because the person who confirmed it is the one who wants to know what it cost. A flavour pass over
    a tool-authored entry is the reachable case — the author does not ask for a person's sentence — so
    that is the run this pins: the shorter answer lands, and the summary names it as lost translation
    rather than leaving it inside the coverage percentage it does not move.
    """
    path = i18n.catalog_path(i18n.PSEUDO_LOCALE)
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Catalog(locale=i18n.PSEUDO_LOCALE)
    seed.add("Servers", LONG, user_comments=[author.AUTHOR_MARKER])
    with path.open("wb") as handle:
        write_po(handle, seed)
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Servers"))
    endpoint = _Endpoint(["1. Ye Olde Servers"])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint, reauthor=True,
    )
    assert report.translated == 1 and not report.refused
    assert _catalog(i18n.PSEUDO_LOCALE).get("Servers").string == SHORT
    report.show()
    assert "1 entry lost translation" in capsys.readouterr().out


# --- the second model (#647's adversarial loop) -----------------------------------------------------

def _reviewer(*answers: str) -> tuple[author.Verifier, _Endpoint]:
    """A second model with its own endpoint, which is the point of the role."""
    endpoint = _Endpoint(list(answers))
    return author.Verifier(base_url="http://reviewer", api_key="sk-lr-x", model="qwen-test",
                           timeout=5.0, client=endpoint), endpoint


# `Keys appear here after the server answers.` is the corpus this half of the file uses, because it is
# the shape #647 measured: a clause a deterministic check has no rule about. Both of these answers pass
# every byte, span, and register check in this module, and one of them stopped translating the *when*.
SENTENCE = "Keys appear here after the server answers."
FULL = "Yer keys be shown here once the server answers."
CLIPPED = "Yer keys be shown."


def test_the_reviewer_s_objection_goes_back_to_the_author_as_feedback(locale_dir, monkeypatch) -> None:
    """Author → verify → guard, in the order the ruling names, with the objection in the middle.

    The reviewer is called *inside* the retry loop rather than after it, and that placement is the whole
    design: the author is told what the reader found missing and answers again at a hotter temperature.
    Overrule after the attempts are spent and the entry is simply lost; overrule in the loop and the two
    models have the conversation the ruling asked for.

    The answer the reviewer overrules here passed every check in this file, which is the reason it exists:
    `CLIPPED` drops the clause that says *when* the keys appear, and no rule about bytes, spans, or the
    brief's register can see that a sentence now answers a different question.
    """
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot(SENTENCE))
    writer = _Endpoint([f"1. {CLIPPED}", f"1. {FULL}"])
    reader, reader_ep = _reviewer("1. it drops when the keys appear", "1. OK")
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=writer, verifier=reader,
    )
    assert report.translated == 1 and not report.refused
    assert _catalog(i18n.PSEUDO_LOCALE).get(SENTENCE).string == FULL
    retry = writer.requests[1]["body"]["messages"][1]["content"]
    assert "the reviewer: it drops when the keys appear" in retry, "the author was not told what to answer"
    # The pair it was shown, not the markers alone: a reviewer that cannot see the English has nothing to
    # compare the answer against, and would refuse the shape rather than the meaning.
    shown = reader_ep.requests[0]["body"]["messages"][1]["content"]
    assert SENTENCE in shown and CLIPPED in shown
    assert (reader.calls, report.verified, report.overruled) == (2, 2, 1)
    assert report.verifier == "qwen-test" and report.verifier_calls == 2
    assert report.calls == 2, "the author's own calls are not the reviewer's"


def test_a_translation_the_reviewer_overrules_lands_fuzzy_not_translated(locale_dir, monkeypatch) -> None:
    """The ruling's fifth point: a verifier is a *check*, so its refusal repairs the #565 way.

    The entry keeps the text it had and gains `fuzzy`, which is what stops it reading as settled work to
    a person and to the next run. Provenance then decides what happens next exactly as it does for a
    deterministic check's refusal — a marked entry is asked again, a person's is theirs to fix — because
    "settled means translated and passing" did not change meaning when a second judge joined, only who is
    doing the passing.

    The same bytes are not put in front of the reviewer twice: the author answered three times with one
    sentence, and the verdict from the first reading is re-applied to the second and third. That is the
    difference between a loop that costs one review per entry and one that costs three for a text nobody
    changed.
    """
    path = i18n.catalog_path(i18n.PSEUDO_LOCALE)
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Catalog(locale=i18n.PSEUDO_LOCALE)
    seed.add(SENTENCE, FULL, user_comments=[author.AUTHOR_MARKER], flags=["fuzzy"])
    with path.open("wb") as handle:
        write_po(handle, seed)
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot(SENTENCE))
    writer = _Endpoint([f"1. {CLIPPED}"] * author.ATTEMPTS)
    reader, _ = _reviewer("1. the answer stops saying when")
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=writer, verifier=reader,
    )
    assert report.translated == 0 and len(report.refused) == 1
    assert "the reviewer" in report.refused[0].reasons[0], report.refused[0].reasons
    assert report.shrank == 0, "nothing was written, so the run took no translation away"
    entry = _catalog(i18n.PSEUDO_LOCALE).get(SENTENCE)
    assert entry.string == FULL, "an overruled answer does not replace the stored form"
    assert entry.fuzzy, "and the form stops reading as settled work"
    assert len(writer.requests) == author.ATTEMPTS
    assert reader.calls == 1, "the same bytes are read once; the verdict is what is re-applied"


def test_the_reviewer_may_not_be_the_model_that_wrote(locale_dir) -> None:
    """One model checking its own output is not an argument, so the run refuses to hold one.

    The named point of the second model is that it is not the first: #647's clause-dropping shape is the
    thing a single model cannot see about itself. A `--verify-model` that resolves to the writing model —
    `auto` against the same endpoint is the usual way to get there — would set up exactly the loop the
    ruling was asked for and then silently measure agreement instead of meaning.
    """
    reader = author.Verifier(base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
                             timeout=5.0, client=_Endpoint([]))
    with pytest.raises(author.AuthorError, match="the model that is writing"):
        author.author_catalog(
            i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
            batch=16, timeout=5.0, client=_Endpoint([]), verifier=reader,
        )


def test_a_reviewer_that_skips_a_line_is_not_a_reviewer_that_approves() -> None:
    """Alignment is verified rather than assumed, and a yes is read narrowly.

    Anything that is not a plain yes counts as a complaint, which fails toward the entry being re-asked
    rather than toward shipping a sentence a reviewer mumbled about. The target-language yeses are in
    there because a reviewer answering in the language it is reading is the normal case, not a fault.
    """
    assert author.parse_verdicts("1. OK\n2. dropped the warning", 2) == {2: "dropped the warning"}
    assert author.parse_verdicts("1. OK\n2. 没问题", 2) == {}
    assert author.parse_verdicts("1. no issues\n2. fine", 2) == {}
    assert author.parse_verdicts("1. OK but the register is off\n2. OK", 2) == {
        1: "OK but the register is off"
    }
    with pytest.raises(author.AuthorError, match="left out"):
        author.parse_verdicts("1. OK", 2)
    with pytest.raises(author.AuthorError, match="twice"):
        author.parse_verdicts("1. OK\n1. still OK", 2)
    with pytest.raises(author.AuthorError, match="of a 2-line review"):
        author.parse_verdicts("1. OK\n2. OK\n3. OK", 2)


def test_an_answer_the_reviewer_never_read_is_not_a_cache_hit(locale_dir, monkeypatch, capsys) -> None:
    """A reviewer changes what the cache may be used for, not only what a run costs.

    The gate is per entry, so switching the reviewer on costs the entries still to be written rather
    than the hundred already vetted by it — and it is a gate on *use* rather than a second cache file,
    so a run without a reviewer keeps working the way it always did. What it cannot do is write an answer
    out of the cache that no reviewer has read, because that would ship the exact thing the reviewer is
    for.
    """
    author.save_cache(
        i18n.PSEUDO_LOCALE,
        {"Servers": {"src": ["Servers"], "out": ["Ye Olde Servers"]}},
        model="gemma-test", brief=PIRATE,
    )
    assert list(author.load_cache(i18n.PSEUDO_LOCALE, model="gemma-test", brief=PIRATE)) == ["Servers"]
    assert author.load_cache(i18n.PSEUDO_LOCALE, model="gemma-test", brief=PIRATE,
                             verified_by="qwen-test") == {}
    assert "never been read" in capsys.readouterr().out
    assert list(author.load_cache(i18n.PSEUDO_LOCALE, model="gemma-test", brief=PIRATE,
                                 verified_by="qwen-test").keys()) == []

    # And in a run: the entry the reviewer never saw is asked for again, and the answer that lands
    # records who read it.
    monkeypatch.setattr(author.extract_mod, "extract", lambda: _pot("Servers"))
    writer = _Endpoint(["1. Ye Olde Servers"])
    reader, _ = _reviewer("1. OK")
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=writer, verifier=reader,
    )
    assert len(writer.requests) == 1, "an unreviewed cache hit was written straight out of the cache"
    assert report.from_cache == 0 and report.translated == 1
    cached = json.loads((author.CACHE_DIR / f"{i18n.PSEUDO_LOCALE}.json").read_text(encoding="utf-8"))
    assert cached["entries"]["Servers"]["verified"] == "qwen-test"


def test_the_clock_line_reads_as_a_duration_and_a_rate():
    """The two things a reader compares: how long, and what came out of that time.

    `calls` says how much the endpoint was asked; it cannot say how long the asking took. The two come
    apart hard enough to matter — a warm pass asks three entries and can still sit for a minute in a
    loaded router's queue — so the duration is reported rather than reconstructed from file timestamps,
    which is how the first corpus run's cost had to be worked out afterwards.
    """
    quiet = author.Report(locale="pir", model="m", total=3, settled=0)
    assert quiet._clock() == "wall clock 0 s; nothing new was authored, so the time went on asking"
    slow = author.Report(locale="pir", model="m", total=3, settled=0, translated=2, elapsed_s=100.0)
    assert slow._clock() == "wall clock 1 m 40 s; 2 authored at 1.2/min of model time"
    quick = author.Report(locale="pir", model="m", total=3, settled=0, translated=120, elapsed_s=41.4)
    assert quick._clock() == "wall clock 41 s; 120 authored at 173.9/min of model time"


def test_a_run_reports_the_wall_clock_it_spent(locale_dir, capsys):
    """The summary line, because a run that does not say what it cost gets asked and cannot answer."""
    endpoint = _Endpoint(["1. Ye Olde Servers\n2. Yer keys\n3. 1 hull\n4. [[P0]] hulls"])
    report = author.author_catalog(
        i18n.PSEUDO_LOCALE, base_url="http://endpoint", api_key="sk-lr-x", model="gemma-test",
        batch=16, timeout=5.0, client=endpoint,
    )
    assert report.elapsed_s > 0, "the run recorded no time, so the summary has nothing to print"
    report.show()
    summary = capsys.readouterr().out
    assert "wall clock" in summary and "of model time" in summary
