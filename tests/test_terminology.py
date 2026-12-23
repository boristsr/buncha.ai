"""#538: the ruled bilingual terminology guide is a document agents and guards both read.

`docs/terminology.md` exists because #533's rulings (plurals, sprinkled English, `token`, status words, six
product coinages, the name of the Analytics page) would otherwise live in ticket comments, where the next
agent re-derives them. Two failures that are the same missing artifact: the `zh-Hans` pilot invented 驻留地
for `residency` because no machine-readable ruling contradicted it, and an agent handed a Chinese bug report
would render 会话保持 as "session persistence" while the templates, the admin API and the docs call it a
**pin**. The guide is the ruling, and this file is what keeps it true.

What is asserted here is **structure and consistency, never a quoted translation** — the same discipline the
locale guards use, so a ruling can be revised without editing a test. The guard names the message id, the
English word, or the property; it does not hard-code 服务器. That is what keeps a language the maintainer
cannot read reviewable: the check is that the table parses, is unambiguous in both directions, is about words
the product actually says, and matches the catalog that ships.

Two guards are deliberately self-cleaning: a ruled word the corpus never says fails the suite (a guide cannot
accrete rows nobody uses), and a ruling marked *pending #537* fails the suite **once #537 lands**, with a
message telling the reader to drop the marker.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from babel.messages.pofile import read_po
from scripts.locale import author, briefs, page_gaps
from scripts.locale import extract as extract_mod
from scripts.locale.terminology import TERMINOLOGY, _alts, _bare, glossary_block, parse

from buncha_ai import i18n
from buncha_ai.config import get_settings
from buncha_ai.main import app

REPO = Path(__file__).resolve().parents[1]
TEMPLATES = REPO / "packages" / "router" / "src" / "buncha_ai" / "templates"
LOCALES_DIR = REPO / "packages" / "router" / "src" / "buncha_ai" / "locale"

# Rulings written for ids #537 has to create first: today they are rendered from Python or from bare
# template text, so there is no message id to answer. The last test in this file asserts they are *still*
# missing, which is what turns each one into a to-do that removes itself. #537's first pass landed the
# badge words (`online`, `offline`, `unreachable`, `revoked`, `ok`, `unknown`, and the model-state and
# disable words), so only `degraded` waits: it survives solely inside the tooltip sentence #537 still has
# to reword, and a row whose English is part of a longer id is not a row the author can answer.
PENDING_537 = {"degraded"}

# Backquoted spans that stay verbatim even though the same word is also a chip's message id: the
# admission reason codes, which the ledger prints as `server_id:reason` and a tooltip has to spell
# exactly. Everything else that is both backquoted and a message id is a chip's own word, and quoting it
# as a literal blocks translating the chip (#537 reworded those to typographic quotes).
VERBATIM_LEDGER_CODES = {("analytics.html", "offline"), ("requests.html", "offline"),
                         ("requests.html", "expired")}


def _corpus_ids() -> list[str]:
    out: list[str] = []
    for msg in extract_mod.extract():
        if not msg.id:
            continue
        out.extend(str(one) for one in (msg.id if isinstance(msg.id, tuple) else (msg.id,)))
    return out


def _corpus_text() -> str:
    return "\n".join(_corpus_ids())


def _guides():
    return parse()


def _brief_reading(guide):
    """A brief that reads this guide, assembled from the guide itself.

    Not a shipped brief — the `zh-Hans` one is what #533's author pass writes — but the guide has to be run
    through the judge a brief would run it through, and a fixture built from `guide.latin` is the shortest
    way to do that without maintaining a second vocabulary nobody reads.
    """
    return briefs.Brief(
        locale=guide.locale,
        language=guide.label,
        voice=f"{guide.label}, the register of a console an operator reads under pressure.",
        keep_terms=frozenset(guide.latin),
        # #561: an entry whose answer *is* the source is a name the guide keeps whole, and the judge's
        # identical-answer rule accepts it only for an id the brief declares. The shipped `zh-Hans`
        # brief carries that list by hand — `test_the_brief_declares_every_name_the_guide_rules_whole`
        # pins the two together — so the fixture derives it and a new whole-name row is legal here the
        # moment it is ruled.
        name_ids=frozenset(row.msgid for row in guide.entries if row.msgid == row.target),
        terminology_locale=guide.locale,
    )


def test_the_guide_exists_and_reads_in_both_directions() -> None:
    """The file is the artifact; a locale section is only useful if a program can look a word up."""
    assert TERMINOLOGY.exists(), "docs/terminology.md is gone: the rulings have nowhere to live"
    guides = _guides()
    assert guides, "docs/terminology.md rules no locale: every section is prose with no table"
    for code, guide in guides.items():
        assert guide.terms, f"{code}: a locale section with no ruled words answers no question"
        assert guide.entries, f"{code}: no whole-id rulings, so a nav label is decided per batch"
        assert guide.inverse, f"{code}: nothing ruled for reading {code} text, so the inverse direction is prose only"
        assert guide.prose, f"{code}: no register note, so nothing tells an agent which Chinese this is"

    zh = guides["zh-Hans"]
    # The two directions, as an agent actually asks them. A word, a nav label ruled as an id, and the
    # inverse of a phrase a Chinese vendor page would use.
    assert zh.target_of("pin") == zh.target_of("pinned")
    assert zh.target_of("Analytics") is not None
    assert zh.english_for("会话保持") is not None
    assert zh.english_for("限流") is not None


def test_the_guide_is_where_an_agent_is_told_to_look() -> None:
    """An undiscoverable guide is re-invented. Both entry points an agent reads name it."""
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    dev = (REPO / "docs" / "development.md").read_text(encoding="utf-8")
    assert "terminology.md" in agents, "AGENTS.md does not point at the terminology guide"
    assert "terminology.md" in dev, "docs/development.md does not point at the terminology guide"


def test_every_ruled_word_is_a_word_the_corpus_says() -> None:
    """No row for a word this product never writes.

    A glossary grows by accretion: someone adds the word they were arguing about, and the judge that reads
    it starts holding the author to vocabulary the UI does not use. Requiring a corpus hit is the cheap
    rule that keeps the guide about this product.

    The hit is the **lexeme**, not one spelling, because that is how the guide is applied: the author asks
    whether a line names a row with `\b{word}[a-z]*` (`scripts/locale/terminology.py`), so *drain* rules the
    sentence that says *queue until it drains*. A check pinned to the bare form would demand the guide hold
    a row only for copy that spells the word exactly as its key does, and #406 is the case that shows the
    two coming apart: the last UI sentence with a bare *drain* was the disable tooltip promising queued work
    would drain, and that sentence had to go with the semantics it described, while the row licensing 排空
    for it still rules the single-model tooltips that survive.
    """
    corpus = _corpus_text()
    missing = []
    for code, guide in _guides().items():
        for row in guide.terms:
            for alt in _alts(row.english):
                bare = _bare(alt)
                if not re.search(r"(?<![A-Za-z])" + re.escape(bare) + r"[a-z]*(?![A-Za-z])", corpus, re.I):
                    missing.append(f"{code}: {row.english!r} (looked up as {bare!r})")
    assert not missing, (
        "ruled terms the corpus never says — delete the row or add the copy that says it:\n  "
        + "\n  ".join(missing)
    )


def test_one_ruling_per_english_word() -> None:
    """A word ruled twice is two answers, and the author takes whichever row it reads first."""
    for code, guide in _guides().items():
        seen: dict[str, str] = {}
        dupes = []
        for row in guide.terms:
            for alt in _alts(row.english):
                key = _bare(alt).lower()
                if key in seen and seen[key] != row.target:
                    dupes.append(f"{key}: {seen[key]!r} and {row.target!r}")
                elif key in seen:
                    dupes.append(f"{key}: ruled twice with the same target — merge the rows")
                seen[key] = row.target
        assert not dupes, f"{code}: an English word with more than one row:\n  " + "\n  ".join(dupes)


def test_the_inverse_map_names_each_thing_once() -> None:
    """中文 → English works only if no Chinese word stands for two of our terms.

    This is the property the logging direction rests on. If 限流 mapped both to `limit` and to `priority`,
    an agent logging a Chinese report would pick one and the title would name the wrong setting.
    """
    for code, guide in _guides().items():
        claims: dict[str, set[str]] = {}
        for row in guide.inverse:
            for alt in _alts(row.source):
                claims.setdefault(alt, set()).add(row.english)
        ambiguous = {word: sorted(eng) for word, eng in claims.items() if len(eng) > 1}
        assert not ambiguous, (
            f"{code}: a {code} word this project calls two things, so the inverse direction cannot be used "
            f"to log an issue:\n  " + "\n  ".join(f"{w} → {e}" for w, e in ambiguous.items())
        )

        # And the same word is not ruled as two different things in the writing direction either.
        target_claims: dict[str, set[str]] = {}
        for row in guide.terms:
            for alt in _alts(row.target):
                target_claims.setdefault(alt, set()).add(_bare(alt_english(row.english)).lower())
        clash = {t: sorted(e) for t, e in target_claims.items() if len(e) > 1}
        assert not clash, (
            f"{code}: one target word ruling two different English words — a reader cannot tell which the "
            f"catalog means:\n  " + "\n  ".join(f"{t} → {e}" for t, e in clash.items())
        )


def alt_english(english: str) -> str:
    """The first spelling in a row's key: alternatives in one row are the same thing, not two rulings."""
    return _alts(english)[0] if _alts(english) else english


def test_a_banned_word_is_never_itself_a_ruling() -> None:
    """The *Never in the catalog* list and the rulings cannot contradict each other."""
    for code, guide in _guides().items():
        banned = {word for word, _ in guide.never}
        assert banned, f"{code}: no forbidden words, so the guide records no rejected option"
        used = []
        for row in guide.terms:
            for alt in _alts(row.target):
                if alt in banned:
                    used.append(f"{row.english!r} → {alt!r}")
        for row in guide.entries:
            for alt in _alts(row.target):
                if alt in banned:
                    used.append(f"{row.msgid!r} → {alt!r}")
        assert not used, (
            f"{code}: a word the guide both forbids and rules, which no author can follow:\n  "
            + "\n  ".join(used)
        )


def test_a_kept_latin_word_is_not_also_translated() -> None:
    """`Kept Latin` and the word table must agree, or an author gets two instructions on one line.

    `token` is the reason this guard exists: #533 decision 3 keeps the unit Latin, and the credential sense
    becomes 令牌. Both are spelled `token` in English, so the split only survives if the *whole-id* rows say
    which word rules they override — which is what `Overrides` is for and what the second half of this test
    requires.
    """
    for code, guide in _guides().items():
        latin = set(guide.latin)
        assert latin, f"{code}: nothing kept Latin, so the guide claims no identifiers"

        conflicts = []
        for row in guide.terms:
            key = _bare(alt_english(row.english)).lower()
            if key in {w.lower() for w in latin} and row.target != _bare(alt_english(row.english)):
                conflicts.append(f"term {row.english!r} → {row.target!r} translates a kept-Latin word")
        # A row whose whole target *is* the kept word is the keep rule written twice, which is what the
        # `token` row does; a row that uses a kept word as the answer to some *other* English word is the
        # mistake — it tells the author to leave prose untranslated.
        borrowed = {
            row.target for row in guide.terms
            if _bare(alt_english(row.english)).lower() not in {w.lower() for w in latin}
        } & latin
        if borrowed:
            conflicts.append(f"used as the answer for another word: {sorted(borrowed)}")
        assert not conflicts, f"{code}: {', '.join(conflicts)}"

        ruled_words = {row.english.lower() for row in guide.terms} | {
            alt.lower() for row in guide.terms for alt in _alts(row.english)
        } | {w.lower() for w in latin}
        unexplained = [
            f"{row.msgid!r} overrides {name!r}, which is not a ruled term or a kept-Latin word"
            for row in guide.entries
            for name in row.overrides
            if name.lower() not in ruled_words
        ]
        assert not unexplained, (
            f"{code}: a whole-id row says it overrides a rule the guide does not state — the override is "
            f"how the author knows the line is an exception, so it has to name a real rule:\n  "
            + "\n  ".join(unexplained)
        )


def test_a_kept_shape_is_enforced_somewhere() -> None:
    """The guide's *Kept shapes* table and `scripts/locale/page_gaps.py` are one rule seen from two sides.

    The guide is where a shape was decided (`quoted literal`, `key, env name or code`, `figure or instant` —
    #353 ruled them in prose and #546 gave the table a row each); the guard is where a shape becomes a pattern
    that runs over served markup. Either half drifting alone is the failure: a row nobody implemented is a
    ruling with no effect, and a pattern the guide does not rule is an exemption somebody granted in code
    without deciding it. #538's follow-up (comment 15804) is why this is a test rather than a note.
    """
    for code, guide in _guides().items():
        ruled = set(guide.kept_shapes)
        assert ruled, f"{code}: the guide rules no *Kept shapes*, so the guard's rules have no ruling"
        missing = sorted(ruled - page_gaps.ALL_SHAPES)
        unruled = sorted(page_gaps.ALL_SHAPES - ruled)
        assert not missing, (
            f"{code}: *Kept shapes* rows with no implementation in scripts/locale/page_gaps.py: "
            f"{', '.join(missing)}"
        )
        assert not unruled, (
            f"{code}: scripts/locale/page_gaps.py enforces shapes the guide does not rule: {', '.join(unruled)} "
            "— a shape is a decision to leave copy untranslated, so it has to be written down where it can be "
            "argued with"
        )


def test_the_brand_the_openapi_schema_carries_is_the_spelling_the_guide_rules() -> None:
    """`info.title` names the product on a surface no template renders, so #926's ruling needs its own check.

    Every other place the name appears is text the guide already governs: a template, a doc, a catalog id a
    translator reads. The schema title is the brand a *client* reads with nobody in the loop — the sentence an
    agent prints when it describes what it connected to — and it is built from the boot setting `app_name`,
    not from a template or a catalog. #926 moved that default rather than hard-coding the brand in `main.py`,
    so both halves are pinned here: the shipped default is a word the guide keeps Latin (read from the guide,
    so a re-spelling that forgets the guide fails rather than passing), and the title follows the setting, so a
    deployment with its own `BUNCHA_AI_APP_NAME` gets its own name and the brand is not stated twice.
    """
    name = get_settings().app_name
    assert name == name.lower(), (
        f"{name!r} is not the all-lower-case spelling #926 rules — the guide can be reworded to agree with a "
        "default that drifted, so the direction the ruling chose is checked here"
    )
    for code, guide in _guides().items():
        assert name in guide.latin, (
            f"{code}: the shipped `app_name` default {name!r} is not in the guide's *Kept Latin* table, so "
            "the brand a client reads is not the brand the guide rules"
        )
    assert app.title == name, "`/openapi.json`'s title no longer comes from `settings.app_name`"


def test_the_guides_own_copy_passes_the_judge_it_is_fed_to() -> None:
    """Every ruled answer has to survive the checks the same guide is embedded in — #533's collision.

    The guide keeps `token` Latin, and the guide answers nine credential ids with 令牌. Both statements sit in
    one document, and until `keeps_for` existed the author's keep-term rule read only the first: the *Ruled
    entries* table's `Overrides` column was prose the judge never consulted, so the copy the guide itself
    rules would have been refused the moment a Chinese run wrote it. A ruling the pipeline cannot follow is
    worse than no ruling — it reads as done.

    The other direction of the same artifact: a ruled id's answer is *required*, so a synonym is refused with
    the ruled wording named. A guide whose rows are advice is a vocabulary list, and #538 exists to stop the
    model choosing the product's words per batch.
    """
    for code, guide in _guides().items():
        brief = _brief_reading(guide)
        for row in guide.entries:
            verdict = author.check_pair(row.msgid, row.target, brief, msgid=row.msgid)
            assert not verdict.reasons, (
                f"{code}: {row.msgid!r} → {row.target!r} is ruled by docs/terminology.md and refused by "
                f"scripts/locale/author.py: {verdict.reasons}"
            )
            # Same id, the ruled wording plus a gloss: not the ruling, so not accepted.
            variant = author.check_pair(row.msgid, f"{row.target}（示例）", brief, msgid=row.msgid)
            assert any("rules this whole id" in one for one in variant.reasons), (
                f"{code}: {row.msgid!r} accepted an answer that is not the ruled wording"
            )


def test_a_banned_word_and_a_wrong_word_are_refused_before_the_run_writes_them() -> None:
    """`Never in the catalog` and a row's *Never write* are enforced by the author, not only by a guard.

    Both lists were documentation: this file checked the shipped catalog for them, which notices after a
    thousand answers are written, on a file nobody rereads. So the judge refuses them per entry, and the two
    are refused with different reasons because the fixes differ — one is a word the locale may never use,
    the other is the right word for a *different* English word on another line.

    Neither may fire on the guide's own wording: 目录 is banned as a label for a model list, and 模型列表 —
    the ruled answer for `catalog` — is not a translator who wrote 目录. Chinese has no word boundary to tell
    the two apart, so :meth:`Guide._says` compares character offsets, and the last loop below asserts that no
    wording the guide rules is refused by the guide.
    """
    for code, guide in _guides().items():
        brief = _brief_reading(guide)
        unruled = "Nothing here names the thing you are asking about."
        for word, _why in guide.never:
            verdict = author.check_pair(unruled, word, brief, msgid="unruled-prose-id")
            assert any("bans" in one for one in verdict.reasons), (
                f"{code}: {word!r} is on the locale's ban list and the author accepts it"
            )
        for row in guide.terms:
            if not row.avoid:
                continue
            source = f"The {row.english.split('/')[0].strip()} is what this line names."
            for word in row.avoid:
                if word in {row.target} | {one.target for one in guide.terms}:
                    continue  # licensed by another ruling: covered by the last loop
                verdict = author.check_pair(source, word, brief, msgid="unruled-prose-id")
                assert any("rules a different word" in one for one in verdict.reasons), (
                    f"{code}: {word!r} is ruled wrong for {row.english!r} and the author accepts it"
                )
        for target in guide._ruled_wordings():
            refused = guide.banned_in(target)
            assert not refused, (
                f"{code}: the guide's own answer {target!r} is refused for {refused}, so the ban matches "
                "characters inside a ruling rather than the word the ruling was written against"
            )


def test_a_ruled_answer_reaches_the_corpus_lines_the_guide_rules_it_for() -> None:
    """平均值 is licensed on every line that says *average*, not only on the one id the guide happens to name.

    The *average* row rules 平均 and bans 均值. Chinese's ordinary noun for the figure is 平均值, and the guide
    says so itself — its accepted answer for the windowed-average sentence ends 才值得给出平均值. But the guide
    named that ruling against an id the extractor does not produce, and a whole-id row is the only thing that
    reaches a line: every real corpus sentence saying *average* was left with 平均 as its only licence, and 均值
    is two of the three characters in 平均值. The first `zh-Hans` author run (#558) refused 31 entries on that
    wording, including lines the guide had told the translator to answer with 平均.

    So the table now rules both forms, and the containment rule that already protects 目录 inside 模型列表 covers
    均值 inside 平均值 with no change to the matcher. Two things are asserted refused beside it, because a licence
    that refused nothing would be a removed rule rather than an informed one: 均值 written as itself, and
    超时时间 — a longer form of a ruling that is genuinely wrong, which the *timeout* row names by name.
    """
    guide = _guides()[i18n.ZH_HANS_LOCALE]
    brief = _brief_reading(guide)

    source = "This line prints an average over the window."
    glued = "这一行打印窗口平均值。"
    assert guide.avoided_in(source, glued) == (), "平均值 refused as a use of 均值"
    assert not any("rules a different word" in one for one in
                   author.check_pair(source, glued, brief, msgid="unruled-prose-id").reasons)

    wrong = "这一行打印窗口均值，不是平均值。"
    assert guide.avoided_in(source, wrong) == (("均值", "平均 / 平均值"),), "the banned word, written as itself"
    assert any("rules a different word" in one for one in
               author.check_pair(source, wrong, brief, msgid="unruled-prose-id").reasons)

    # A longer form the guide rules wrong by name stays wrong: 超时时间 contains the ruling 超时, and that is
    # not a licence, because the *timeout* row says 超时 and nothing glued after it.
    assert guide.avoided_in("The timeout is what this line names.", "超时时间太长。") == (("超时时间", "超时"),)

    # The other half of the guide keeps its stricter match on purpose: a locale-wide ban is a string match
    # because the guide says the word may never be used, so gluing does not license it.
    assert any(word == "目录" for word, _why in guide.banned_in("这是模型目录。")), (
        "a locale-wide ban stopped firing inside longer copy, which is the half the guide rules as never"
    )


def test_a_banned_word_stays_available_for_the_word_it_is_right_for() -> None:
    """A line that names `agent` and `client` has to be able to write 代理 and 客户端.

    The *agent* row rules 代理 and lists 客户端 as never-write — 客户端 for a tunnel agent would read as the
    caller — and that ruling is only followable while 客户端 is *also* the ruled answer for `client`. Without
    the row, 11 of the second `zh-Hans` run's entries (#558) were refused for writing the normal word for
    `client` on a line that happened also to say `agent`: the licence is read per row the source names, so an
    unruled word is unlicensed, while the same catalog happily writes 客户端 51 times on lines that name only
    `client`. Same shape one row down: the *revoke* row bans 禁用, which is the ordinary verb for `disable`,
    and *Ruled entries* already answers the chip `disabled` as 已禁用.

    The fix is in the table, and so is everything that must stay refused, which is what the second half of
    each pair below is for: a row's never-write word still fires on a line that names only its own English
    word, or the two rulings collapse into one instruction and 代理 stops meaning agent.
    """
    guide = _guides()[i18n.ZH_HANS_LOCALE]
    brief = _brief_reading(guide)

    assert guide.target_of("client") == "客户端", "the guide does not rule the word the agent row competes with"
    assert guide.target_of("clients") == "客户端"

    both = "Sign every browser session out: client keys and tunnel agent connections keep working."
    answer = "退出所有浏览器会话：客户端密钥和隧道代理连接仍然继续工作。"
    assert guide.avoided_in(both, answer) == (), guide.avoided_in(both, answer)
    assert not any("rules a different word" in one for one in
                   author.check_pair(both, answer, brief, msgid="unruled-prose-id").reasons)

    alone = "The tunnel agent dials out, so this machine does not have to open a port."
    wrong = "隧道客户端主动外呼，所以这台机器不需要开放端口。"
    assert guide.avoided_in(alone, wrong) == (("客户端", "代理"),), "agent stopped ruling 代理"

    revoke = "Revoke this credential: the router stops accepting it at once."
    assert guide.avoided_in(revoke, "撤销并禁用该凭据：路由器会立即停止接受它。") == (("禁用", "撤销"),), \
        "revoke stopped ruling 撤销"
    assert guide.avoided_in("Hide or disable this server without deleting it.",
                            "隐藏或禁用这台服务器，而不删除它。") == ()


# A placeholder slot: `<model>` the way a template escapes it (`&lt;model&gt;`), or a `<code>` literal.
# The copy inside is data the answer reproduces byte for byte — the address a client types, the flag the
# form accepts — not vocabulary the guide rules, so a row that keeps the slot does not keep the word
# inside it. Bare `<strong>` and friends are not slots: their contents are the copy, which is why
# `author._PROTECTED` protects those tags and leaves the words between them the model's to flavour.
_SLOT = re.compile(r"&lt;.*?&gt;|<code[^>]*>.*?</code>")


def _outside_slots(text: str) -> str:
    """The copy with every placeholder slot's contents removed."""
    return _SLOT.sub(" ", text)


def test_a_word_that_is_two_things_is_ruled_on_every_id_that_uses_it() -> None:
    """A word the guide both keeps and translates cannot be left to the word rule.

    `token` is the case #533 had to settle: `Total tokens` → 总计 Tokens keeps the Latin unit, `Tokens` → 令牌
    does not, and a locale-wide keep list can only say one. So the split is carried per id, and this guard is
    what makes that exhaustive rather than opportunistic: every corpus id that *is* a name (a header, a chip,
    a button — not a sentence) and contains such a word has to have its own row, because the word rule
    undecidably gets half of them wrong. A sentence is exempt: there the word is being said rather than
    naming a column, which is the half the maintainer's ruling sends to 令牌.
    """
    ids = _corpus_ids()
    missing: list[str] = []
    for code, guide in _guides().items():
        ruled = {row.msgid for row in guide.entries}
        for row in guide.terms:
            key = _bare(row.english)
            if len(key) < 3:
                continue
            # The split is about the word *as vocabulary*. #561's Public-id prefix row answers a msgid
            # whose `<model>` the template escapes as `&lt;model&gt;`, and its target reproduces the span
            # byte for byte — the address a client types has to stay ASCII — so reading that span as
            # "keeping the word model" would split a word the guide translates everywhere else and demand
            # a row for every id that quotes the slot. The slot is data on both sides; see `_SLOT`.
            answers = [one.target for one in guide.entries
                       if key.lower() in _outside_slots(one.msgid).lower()]
            answers += [row.target]
            keeps = [one for one in answers if key.lower() in _outside_slots(one).lower()]
            translates = [one for one in answers if key.lower() not in _outside_slots(one).lower()]
            if not keeps or not translates:
                continue  # one answer for the word everywhere: the word rule is enough
            for one in ids:
                if one in ruled or one.rstrip().endswith((".", "?", "!")) or len(one) >= 60:
                    continue
                if re.search(rf"\b{re.escape(key)}[a-z]*\b", one, re.I):
                    missing.append(f"{code}: {one!r} uses {key!r}, which this guide both keeps and translates")
    assert not missing, (
        "a split word reached a name the guide does not rule — add the id to *Ruled entries* with its "
        "answer, or the author will be held to a keep rule that is wrong for half of them:\n  "
        + "\n  ".join(sorted(missing))
    )


def test_the_id_word_row_is_one_ruling_for_both_spellings() -> None:
    """#561: `id` gets a word row of its own, in the family-row shape, because the prose verdict is one
    verdict for the word — 编号 for a serial number, 标识符 for an identifier — and the number does not
    split it.

    It cannot be two rows: the guide rules its map one-to-one, and two rows answering the same word
    with the same pair of targets is the contradiction the inverse-map guard refuses. It cannot be a
    *Kept Latin* row either: `id` is not kept locale-wide — it is kept per id, in the name-shaped
    headers — which is the `token` shape (#533 decision 3) and what the test below pins. The two-things
    guard cannot carry this ruling: its key is shorter than its threshold, so nothing but this test and
    `test_every_name_shaped_id_has_its_own_row` notices the split.
    """
    zh = _guides()["zh-Hans"]
    rows = [row for row in zh.terms if {"id", "ids"} & set(_alts(row.english))]
    assert len(rows) == 1, (
        f"zh-Hans: {len(rows)} word rows claim `id` or `ids`; the ruling is one row for both spellings "
        "(the `cluster / fleet` shape), because a prose id gets one verdict class whichever number it is"
    )
    assert set(_alts(rows[0].english)) == {"id", "ids"}, (
        "the `id` row must rule both spellings — a row for `id` alone leaves `ids` to the per-id rows, "
        "and the plural prose ids have no word rule to read"
    )


def test_every_name_shaped_id_has_its_own_row() -> None:
    """#561's enforcement: `id` is ruled per id, the shape #533 ruled for `token`, and no existing guard
    reaches it — the two-things guard skips a key shorter than three letters, so without this test a
    name-shaped id the guide does not rule is decided per batch by a word rule that is wrong for half
    of them.

    The filter is the two-things guard's own: a name is a short id that does not end in sentence
    punctuation, carrying a word that starts with `id` in any inflection. That is why the label
    `Identity` and the state `Not idle` carry rows too — the guard's shape of "uses the word", applied
    to the word #561 ruled, and the catalog's answers to both are already in the committed zh-Hans
    file. A sentence is exempt: #561 sends the sentence's `id` to 编号/标识符 through the word row, and
    the long tooltip ids carry their verdict in the sentence itself.
    """
    ids = _corpus_ids()
    missing: list[str] = []
    for code, guide in _guides().items():
        ruled = {row.msgid for row in guide.entries}
        for one in ids:
            if one in ruled or one.rstrip().endswith((".", "?", "!")) or len(one) >= 60:
                continue
            if re.search(r"\bid[a-z]*\b", one, re.I):
                missing.append(f"{code}: {one!r} carries an `id` word the guide does not rule per id")
    assert not missing, (
        "an id-shaped name reached the corpus without a row — #561 rules `id` per id, so give it to "
        "*Ruled entries* with its answer:\n  " + "\n  ".join(sorted(missing))
    )


def test_the_owner_id_pair_is_not_a_name_shaped_id() -> None:
    """#822's containment view adds `owner_id`/`owner_username` to `TokenOut` — schema fields, not
    message ids — so the name-shaped guard above never sees them, and this pins that it should not:
    a field name is an identifier the API prints, the *key, env name or code* shape, and the page's
    rendered column is the ruled `Owner` header, which the extractor already finds. If a future change
    ever puts an `id`-shaped word into template copy itself, the guard above catches it; this test
    exists so the day it does not, the reason is written down."""
    ids = _corpus_ids()
    assert not [one for one in ids if "owner_id" in one or "owner_username" in one], (
        "an owner field name reached template copy — schema fields stay in schemas/admin.py, and the "
        "page renders the ruled `Owner` header"
    )


def test_a_bare_host_name_is_an_address_and_no_dotted_token_is() -> None:
    """#561's question 2: `localhost` in prose is an address-shaped fact, so the *figure or instant*
    license covers it — the two servers.html ids that say an engine "on your LAN or on localhost is
    never warned about" keep the name, and without an alternative here both the judge's stray-Latin
    check and the page scanner read it as undeclared copy.

    The license is for host names as addresses, not a general permission for any Latin word, so the
    alternative is the name the corpus writes and not a shape for every dotted token: `buncha.ai` is
    the product name the *Kept Latin* table rules, and `e.g` is an abbreviation — a pattern that
    matched them would be the general permission the ruling refuses, and would take the product name
    away from the table that rules it.
    """
    pattern = page_gaps.SHAPE_PATTERNS["figure or instant"]
    assert pattern.search("an engine on your LAN or on localhost is never warned about"), (
        "`localhost` in prose is not covered by the address shape, so the judge refuses the two "
        "servers.html ids that keep it (#561 ruling, question 2)"
    )
    assert not pattern.search("buncha.ai sits in front of every engine you run"), (
        "the address shape swallowed the product name — the license is for host names as addresses, "
        "not for any dotted token"
    )
    assert not pattern.search("see e.g. the docs for the flag")


def test_the_brief_declares_every_name_the_guide_rules_whole() -> None:
    """An answer identical to its source is legal only where the brief declares the id a name.

    #561 rules the bare `ID` column header keeps `ID` — the ecosystem prints it as a name — and the
    judge's identical-answer rule refuses any id the brief has not declared, so the guide's row and
    the brief's `name_ids` are one ruling seen from two sides. A row added to the guide without
    joining the list is a ruling the author pass cannot write, and nothing else notices: the
    guide-copy test reads a fixture brief that derives the list from the guide itself.
    """
    zh = _guides()["zh-Hans"]
    names = {row.msgid for row in zh.entries if row.msgid == row.target}
    brief = briefs.brief_for(i18n.ZH_HANS_LOCALE)
    undeclared = sorted(names - set(brief.name_ids))
    assert not undeclared, (
        f"zh-Hans: {', '.join(undeclared)} rule an answer identical to the source but are not in the "
        "brief's `name_ids`, so the judge refuses the guide's own ruling"
    )


def test_a_ruled_id_is_an_id_the_extractor_finds() -> None:
    """A ruling that does not match a real message id protects nothing.

    Ids are copy-pasted from what extraction finds, because the guard is only useful if the author's answer
    is looked up by the same string. The pending rows are the one allowed exception, and the last test
    checks they are still pending.
    """
    ids = set(_corpus_ids())
    stale = []
    for code, guide in _guides().items():
        for row in guide.entries:
            if row.msgid in ids or row.msgid in PENDING_537:
                continue
            near = sorted(i for i in ids if i.lower() == row.msgid.lower())[:3]
            stale.append(f"{code}: {row.msgid!r} is not a message id"
                         + (f" (near match: {near})" if near else ""))
    assert not stale, "ruled ids that do not exist — the English changed and the guide did not:\n  " + "\n  ".join(stale)


def test_a_ruled_entry_keeps_what_its_english_quotes_in_backquotes() -> None:
    """A ruling cannot promise a translation that the catalog rules would then refuse.

    Backquoted spans inside copy are protected byte for byte in every locale, and that is not a
    translatable thing: it is the literal the code compares. So a *Ruled entries* row whose Chinese drops
    such a span is a ruling nobody may follow — the author would be asked for 可路由 by the guide and refused
    by `scripts/locale/author.py` for losing `` `routable` ``. The failure is written as the finding it
    really is: the **English copy** has to stop quoting the word before the word can be translated. #537 is
    that change, for the Routing column's tooltip.
    """
    ids = set(_corpus_ids())
    blocked = []
    for code, guide in _guides().items():
        for row in guide.entries:
            if row.msgid not in ids:
                continue  # pending rows are covered by test_a_pending_ruling_is_still_pending
            for span in re.findall(r"`([^`]+)`", row.msgid):
                if span not in row.target:
                    blocked.append(
                        f"{code}: {row.msgid!r} protects {span!r}, but the ruling is {row.target!r}"
                    )
    assert not blocked, (
        "ruled entries that drop a protected span — change the English wording first, then the ruling:\n  "
        + "\n  ".join(blocked)
    )


def test_no_copy_quotes_a_chip_word_as_a_literal() -> None:
    """A tooltip that puts a badge's word in backquotes makes that badge untranslatable.

    A backquoted span is protected bytes: `scripts/locale/author.py` refuses an answer that drops it, so
    a locale must reproduce the English even after the chip itself is translated. The page would then
    explain `routable` beside a chip reading 可路由 — a word it no longer prints. #537 reworded the tooltips
    to name such words in typographic quotes, which a translator may render, and left backquotes to what
    the router prints verbatim.

    The guard reads the corpus, not a list of phrases, so a new tooltip that reaches for backquotes around
    a translatable word fails in the commit that adds it. It reports the file and line the id came from.
    """
    ids = set(_corpus_ids())
    offenders = []
    for message in extract_mod.extract():
        msgid = message.id
        if not msgid or isinstance(msgid, tuple):
            continue
        text = str(msgid)
        where = ",".join(f"{Path(p[0]).name}:{p[1]}" for p in (message.locations or []))
        files = {Path(p[0]).name for p in (message.locations or [])}
        for span in re.findall(r"`([^`]+)`", text):
            allowed = bool(files) and all((f, span) in VERBATIM_LEDGER_CODES for f in files)
            if span in ids and not allowed:
                offenders.append(f"{where}: `{span}` is a message id quoted as a literal")
    assert not offenders, (
        "copy that quotes a translatable word as a protected literal — name it in typographic quotes "
        "instead, or the chip cannot be translated:\n  " + "\n  ".join(sorted(offenders))
    )


def test_a_pending_ruling_is_still_pending() -> None:
    """Self-cleaning: once #537 turns a badge word into a message id, this test fails until the marker goes.

    A guide that quietly keeps saying "pending" is worse than no guide: the author sees an id listed, finds
    no id in the corpus, and improvises. The failure message names the row to fix.
    """
    ids = set(_corpus_ids())
    landed = sorted(i for i in PENDING_537 if i in ids)
    assert not landed, (
        "these ids exist now, so they are no longer pending — drop them from PENDING_537 in this test and "
        f"the **pending #537** marker in docs/terminology.md: {landed}"
    )


def test_every_nav_label_the_ui_shows_has_a_ruling() -> None:
    """The page names are the copy a reader sees on every page; none of them may be decided per batch."""
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    labels = re.findall(r"{% trans %}([^%{}]+?){% endtrans %}", base)
    guides = _guides()
    for code, guide in guides.items():
        unruled = [label for label in labels if guide.target_of(label) is None]
        assert not unruled, (
            f"{code}: navigation labels with no ruling, so each author guesses:\n  "
            + "\n  ".join(sorted(set(unruled)))
        )


def test_every_cited_source_is_defined_and_every_defined_source_is_cited() -> None:
    """The evidence column is the point of the file: a ruling without a link is a preference.

    Counted on either side of the `## Sources` heading, because the same tag string appears as a citation
    and as a definition — reading the whole file at once cannot tell them apart, and a reference list that
    quietly keeps a link nothing cites is how a guide turns into a bibliography.
    """
    text = TERMINOLOGY.read_text(encoding="utf-8")
    head, _, tail = text.partition("## Sources")
    defined = dict(re.findall(r"^\[([a-z0-9-]+)\]: (\S+)", tail, re.M))
    assert defined, "docs/terminology.md defines no sources, so nothing here can be checked by a reviewer"
    for key, url in defined.items():
        assert url.startswith(("http://", "https://")), f"[{key}] is not a URL: {url}"

    cited = set(re.findall(r"\[([a-z0-9-]+)\]", head))
    assert not cited - set(defined), f"cited without a definition: {sorted(cited - set(defined))}"
    assert not set(defined) - cited, f"defined but never cited — a dead reference: {sorted(set(defined) - cited)}"


def test_the_shipped_catalog_uses_no_banned_word() -> None:
    """Once a locale ships, its catalog is checked against the guide that ruled it.

    The check names the banned word, never a good one, so it stays reviewable for a language the maintainer
    cannot read: the failure says which row of the guide the catalog contradicted.
    """
    guides = _guides()
    for code, guide in guides.items():
        po = LOCALES_DIR / code / "messages.po"
        if not po.exists():
            pytest.skip(f"{code} has no committed catalog yet (#538's guide precedes its author pass)")
        catalog = read_po(po.open("rb"))
        banned = dict(guide.never)
        hits = []
        for msg in catalog:
            if not msg.id or not msg.string:
                continue
            strings = msg.string if isinstance(msg.string, tuple) else (msg.string,)
            for text in strings:
                for word, why in banned.items():
                    if word in str(text):
                        hits.append(f"{msg.id!r}: {word!r} ({why})")
        assert not hits, (
            f"{code}'s catalog uses words the guide forbids:\n  " + "\n  ".join(hits)
        )


def test_the_glossary_the_author_reads_comes_from_the_same_table() -> None:
    """`briefs.py` embeds `glossary_block`; if the block were written by hand it could drift from the doc.

    Pirate is the deliberate exception: its rules are a flavour brief in `scripts/locale/briefs.py`, not a
    natural-language ruling, and it has no section here. #498's flavour rulings are not movable into this
    file by a locale ticket.
    """
    guides = _guides()
    for code, guide in guides.items():
        block = glossary_block(code)
        assert block, f"{code}: no glossary block, so the author prompt has no rulings in it"
        for row in guide.terms:
            assert row.target in block, f"{code}: {row.english!r} is ruled but not in the prompt block"
        for word in guide.latin:
            assert f"keep as-is: {word}" in block, f"{code}: {word!r} is kept but the prompt does not say so"
        for row in guide.entries:
            assert row.target in block, f"{code}: {row.msgid!r} is ruled but not in the prompt block"
    assert glossary_block("pir") == "", "Pirate is ruled in scripts/locale/briefs.py, not in the terminology guide"
    assert glossary_block("no-such-locale") == ""

    # The wiring, both ways: a brief that points at a guide gets it in the ask, and one that does not (Pirate)
    # is not suddenly told a vocabulary its judge does not enforce.
    with_guide = [locale for locale, brief in briefs.BRIEFS.items() if brief.terminology_locale]
    for locale in with_guide:
        brief = briefs.BRIEFS[locale]
        prompt = author.system_prompt(brief)
        assert "already ruled" in prompt, f"{locale}: declares a guide the prompt does not carry"
        for row in guides[brief.terminology_locale].terms:
            assert row.target in prompt, f"{locale}: the prompt omits the ruling for {row.english!r}"
    for locale, brief in briefs.BRIEFS.items():
        if not brief.terminology_locale:
            assert "already ruled" not in author.system_prompt(brief), (
                f"{locale}: no terminology_locale but the prompt speaks of ruled terminology, which means "
                "the ask and the judge disagree about where this locale's words live"
            )


def test_a_brief_enforces_every_word_its_guide_keeps_latin() -> None:
    """The guide's *Kept Latin* list is the ruling, and the judge has to be holding it on an ordinary line.

    `Brief.keep_terms` used to be the enforcement point, and this test compared the two lists. #538 moved
    the vocabulary into the guide — `Guide.keeps_for` hands *Kept Latin* to the judge on every line, plus
    whatever the brief adds — so asserting that `keep_terms` repeats the guide would ask for the second
    list the guide exists to remove. What still has to be asserted is the two things a duplicate list used
    to guarantee: that the keep list the judge resolves actually contains the ruling, and that a brief
    cannot contradict one.
    """
    guides = _guides()
    gaps = []
    clashes = []
    for locale, brief in briefs.BRIEFS.items():
        if not brief.terminology_locale:
            continue
        guide = guides.get(brief.terminology_locale)
        assert guide is not None, (
            f"{locale}: terminology_locale {brief.terminology_locale!r} names no section of "
            "docs/terminology.md"
        )
        # What an ordinary line is held to: the merged list `check_pair` passes to the keep rule.
        held = guide.keeps_for(None, brief.keep_terms)
        missing = sorted(set(guide.latin) - set(held))
        if missing:
            gaps.append(f"{locale} → {brief.terminology_locale}: the judge holds none of {missing}")
        # A brief that keeps a word Latin while the guide rules a target for it is two answers for one
        # word, and the pair is what `token`'s split exists to avoid: 令牌 in a sentence, Latin in a header.
        ruled = {one.english.casefold() for one in guide.terms}
        clash = sorted(one for one in brief.keep_terms if one.casefold() in ruled)
        if clash:
            clashes.append(f"{locale}: keep_terms {clash} contradicts a *Ruled terms* row")
    assert not gaps, (
        "a brief does not enforce every word its guide keeps Latin — the guide's list is the ruling, and "
        "the keep list the judge reads is what refuses an answer that translated it:\n  "
        + "\n  ".join(gaps)
    )
    assert not clashes, "a brief and its guide rule the same word two different ways:\n  " + "\n  ".join(clashes)


def test_the_guide_names_the_plural_ruling_it_describes() -> None:
    """#533 decision 1 is written down where the tooling will be changed by it.

    The guide says `zh-Hans` declares `nplurals=1`; `scripts/locale/sync.py` and `buncha_ai.i18n` still
    assume two forms. A reader who only ever reaches the guide must learn that a locale may rule one form,
    or they will read the tooling's behaviour as the rule.
    """
    text = TERMINOLOGY.read_text(encoding="utf-8")
    assert "nplurals=1" in text, "the one-form plural ruling is not stated where an agent will find it"
    for code, guide in _guides().items():
        if "nplurals=1" in guide.prose or "nplurals=1" in text:
            continue
        raise AssertionError(f"{code}: a locale section that does not say how many plural forms it uses")
