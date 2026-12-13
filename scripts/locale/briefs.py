"""The per-locale style brief (#498): the only place a locale's voice is written down.

The pipeline in `scripts/locale/author.py` is locale-agnostic on purpose — the maintainer's condition
on replacing the word-substitution generator was *"I expect that all future translations will also use
an LLM workflow, so this will also test the same workflow"*. So everything that makes Pirate sound
like Pirate, and everything that will make a real language sound like itself, is data in one of these
`Brief`s and nothing is hard-wired in the machinery:

* **voice** is the style in prose, and it is what the model reads as its brief. Pirate's quotes the
  maintainer's own words from #353 and #388, which is the only way a generated locale can be judged
  against what it was asked to be.
* **keep_terms** are the tokens that are not prose — units the router prints, wire words a reader
  matches against an API response. A real language needs this list more than Pirate does (`Tok/s`
  translated into "tokens per second" prose in a column header is a header that no longer matches the
  figure under it), so it is validated rather than hoped for.
* **abbreviations** pairs a keep term with the phrase it stands for, which is the one distinction the
  keep-term rule cannot make on its own: `Tok/s` where the English said "tokens per second" is the same
  measurement shorter, and where it said "Tokens" it is a rate printed under a count. Only the brief
  knows which term means what, so the permission is data, not a heuristic.
* **register** says what a *label* has to keep doing. It is the surviving half of #388's ruling after
  the maintainer relaxed it: renaming the thing a header names is allowed ("No vessels in the fleet"),
  but a table header that comes back as a sentence is a broken table.
* **examples** anchor the register far more reliably than adjectives do, which is why six real lines
  of the target style are worth more than a paragraph describing it.
* **flavour and names** are the two things #498's ruling separates from the rule against handing English
  back. A short label has to be genuinely re-worded; an id that is a *measurement and its unit* may keep
  the English plus a tail (`unit_headers`), and an id that is a *protocol or a printed format* is answered
  with the English and nothing added (`name_ids`). Both are declared sets of message ids rather than a
  judgement, because recognition is done on shape in `scripts/locale/author.py` — there is no list of
  flavour words to miss — and a permission to ship English is only as safe as an audit that can print it.

A locale with no brief here is not machine-authored: it is a person's catalog, and `sync` merges new
ids into it and leaves them empty for them. That is how a language arrives without this file knowing
anything about it.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field

from buncha_ai import i18n


@dataclass(frozen=True)
class Brief:
    """How one locale's catalog is to be written, as the model needs to be told it."""

    locale: str
    # How the prompt addresses the target language. Not the UI label (`i18n.LOCALE_LABELS`) and not a
    # dialect lecture: it is the noun the model is being asked to write *in*.
    language: str
    voice: str
    register: str = ""
    # Tokens that are not prose: units, wire words, product names. Every one present in the English
    # source must appear unchanged in the translation.
    keep_terms: frozenset[str] = frozenset()
    # What a keep term is an abbreviation *of*, which is the distinction the strict rule could not make:
    # `Tok/s` written where the English said "tokens per second" abbreviates what the page already said,
    # while `Tok/s` where it said "Tokens" prints a rate under a count. Only an introduction the English
    # itself licenses is allowed, and only a person knows what a term means, so the licence is data.
    abbreviations: Mapping[str, str] = field(default_factory=dict)
    # A translation may grow, because flavour costs characters; it may not turn a label into a
    # paragraph. The bound is `len(source) * max_growth + max_added`, and prose is allowed looser
    # because an English sentence compressed to a phrase has lost a fact.
    max_growth: float = 1.6
    max_added: int = 18
    prose_growth: float = 2.2
    prose_added: int = 40
    examples: tuple[tuple[str, str], ...] = ()
    # The ids that are **a measurement's name plus its unit**, not prose. These are the only entries the
    # judge will accept as "the English, plus flavour", and only for the reason the maintainer ruled on
    # #498: a column header is what the column says it holds, so `Avg TTFT (ms)` renamed is a table
    # claiming a figure it does not carry. Everything *not* on this list has to be genuinely re-worded —
    # `Error rate, matey` is not a translation of `Error rate`. Declared rather than inferred, so the list
    # is a set of decisions a guard can print, and a new id joins it by an edit somebody has to make.
    unit_headers: frozenset[str] = frozenset()
    # The ids that are **a name** — a vendor, an API shape, a format — rather than something to say. For
    # these the English *is* the correct answer, so the rule against handing the English back does not
    # apply: `OpenAI /v1` translated is a page that names a protocol the router does not speak. This is
    # the narrowest possible permission (the bare English, and not the English plus a flourish), and like
    # `unit_headers` it is declared ids rather than a judgement, so a guard can audit and print it.
    #
    # It is also the list a real language needs first. A `zh-Hans` catalog keeps `Buncha.AI`, model ids
    # and protocol names in Latin script for exactly the same reason, and the author would otherwise
    # spend its whole retry budget trying to translate words that must not move.
    name_ids: frozenset[str] = frozenset()
    # The locale whose ruled terminology guide (`docs/terminology.md`) this brief reads, so the model is
    # given the words the project already decided instead of choosing them again per batch (#538). Empty
    # means the locale is ruled *inside this file* instead, which is Pirate's case: its rulings are a
    # flavour brief, not a natural language's vocabulary, and #498's flavour rules do not move into a
    # terminology table on a locale ticket.
    terminology_locale: str = ""
    # The comment that marks the catalog as generated, so nobody hand-edits a file the next run
    # rewrites. `write_po` wraps the block, so each line carries its own `#`.
    header_comment: str = ""

    def budget(self, source: str) -> int:
        """The character limit for translating ``source``: prose gets room, a label does not."""
        # Terminal punctuation is the cheapest signal that this id is a sentence rather than a label,
        # and it is the one the corpus already agrees with: 525 of its ids end in `.` and the rest are
        # almost all words. A colon-ended label (a legend's "Period:") reads as a heading, so it takes
        # the label's budget.
        if source.rstrip().endswith((".", "?", "!")):
            return int(len(source) * self.prose_growth) + self.prose_added
        return int(len(source) * self.max_growth) + self.max_added

    def may_introduce(self, source: str, term: str) -> bool:
        """Whether the English already said what ``term`` stands for, so writing it is no lie.

        The keep-term rule refuses a term the translation brought in, which is right for a product name
        and wrong for a unit the English spelled out: "live tokens per second" and "live Tok/s" label the
        same figure, and a locale is entitled to the shorter one. A gloss in `abbreviations` is therefore
        a licence to abbreviate — and only that. A term with no gloss may never be introduced.
        """
        gloss = self.abbreviations.get(term, "")
        return bool(gloss) and gloss.casefold() in source.casefold()

    def fingerprint(self) -> str:
        """What the translation cache keys on: any change here reopens every entry.

        The cache exists so a run of ~1,100 calls is resumable and a re-run is cheap, which only holds
        if its key describes *the brief that produced the answer*. A model answer obtained under the
        old voice cannot be reused as an answer to the new one, and a stale hit is a silent style
        regression — cheaper to re-translate than to detect after the fact.

        What a *translation* turns on is here; what a *judge* turns on is not. `unit_headers` and
        `name_ids` decide which answers the checks accept, and `load_cache` puts every stored answer
        through the current checks anyway, so a permission change reopens exactly the entries it makes
        invalid instead of the other ~1,100. Hashing them would cost a full re-authorship to reach the
        same catalog.
        """
        blob = "\n\x1e\n".join(
            [
                self.locale,
                self.language,
                self.voice,
                self.register,
                "\n".join(sorted(self.keep_terms)),
                f"{self.max_growth}|{self.max_added}|{self.prose_growth}|{self.prose_added}",
                "\n".join(f"{src}\t{out}" for src, out in self.examples),
            ]
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


# `Tok/s`, `TTFT` and `TTFT`'s cousins are what a column header says the column holds, and a reader
# matches the header against the figure under it and against the request log; `Buncha.AI` is the
# product's name. Pirate rewrites almost everything, so the list is short — but it is the same shape
# a `zh-Hans` brief will need a long version of, which is why it exists here at all.
_PIRATE_KEEP: frozenset[str] = frozenset({"Tok/s", "TTFT", "Buncha.AI"})

# The column headers and cells that are a measurement and its unit (#498's ruling: these keep the flourish
# tail, and are not exempt from the no-English rule). Every one is a decision, so the list is asserted
# against the shipped catalog in `tests/test_ui_locale.py`: an id belongs here only if it names a quantity
# and its unit, and only if it is really an id the catalog answers.
#
# Deliberately absent: `API key`, `Engine URL`, `From (UTC)`, `ID`, `engine extras, JSON` and their like.
# Those name a *thing* rather than a quantity, and a thing can be renamed — `Yer API key` is a translation
# of `API key` in a way that `Prefill tok/s, arrr` is not a translation of `Prefill tok/s`.
_PIRATE_UNITS: frozenset[str] = frozenset({
    "Avg TTFT (ms)", "Avg decode (ms)", "Avg latency (ms)", "Avg prefill / TTFT (ms)",
    "Avg queue wait (ms)", "Avg total (ms)", "Decode tok/s", "Decode tok/s (avg)", "Load wait (ms)",
    "Output tok/s", "Output tok/s (avg)", "Prefill tok/s", "Prefill tok/s (avg)",
    "Queue / TTFT / Latency avg (ms)", "Queue removed (ms avg)", "Rebuild (ms)", "Rebuild cost (ms avg)",
    "Removed (ms)", "TTFT (ms)", "TTFT / Latency (ms)", "Tok/s (live)", "Tok/s avg", "Total (ms)",
    "Wait (ms)", "Wait (ms avg)", "Wait on would-flip (ms)", "fastest (EWMA tok/s)",
})

# The ids that are a name, not something to say. `OpenAI /v1` and `Anthropic Messages` are the two API
# shapes the router speaks — a page that calls them `OpenAI /v1, arrr` is not funny, it is a third
# protocol the reader goes looking for — and `%(seconds)ss` is a duration format with no word in it at
# all. All three are answered with the English, which the rule against the English would otherwise
# refuse and the author would then burn its retries on. Audited in `tests/test_ui_locale.py` against the
# same test a reviewer can read: every word of these ids is a proper name, so none of them is prose.
#
# Deliberately absent: `Anthropic`, `OpenAI` and `Google` where they sit *inside* a sentence — the name
# stays, the sentence around it is translated, and that is the keep-term rule's job, not this one.
_PIRATE_NAMES: frozenset[str] = frozenset({"OpenAI /v1", "Anthropic Messages", "%(seconds)ss"})

PIRATE = Brief(
    locale=i18n.PSEUDO_LOCALE,
    language="Pirate English",
    voice=(
        "Pirate English, deliberately over-the-top and tongue in cheek. The maintainer's own brief: "
        "*\"full of 'yarr' and 'ahoy mateys' etc. dollars should be doubloons\"*, and *\"the point of "
        "the pirate translation is to be over-the-top tongue in cheek obvious, not technically "
        "accurate\"*.\n"
        "So write it like a crew ran the machine: `arrr` / `yarrr`, `ahoy`, `matey`, `aye`, `bilge`, "
        "`scuttle`, `avast`, `blimey`; `doubloons` or `booty` for money, cost and price; `ye`, `yer`, "
        "`me` for you, your and my; `be` for is and are; `wi'` for with; `nay` for not. Give a sentence "
        "a pirate's rhythm instead of a word-for-word rendering, and rename freely where the reader "
        "will still follow: servers are the fleet and its hulls, a signup is joining the crew, signing "
        "out is walking the plank.\n"
        "Vary the flavour. `arrr` on the end of every line is a stamp, not a style: some lines take a "
        "prefix, some a suffix, some only a re-worded noun, and a two-word label often needs nothing "
        "but `yer` in front of it."
    ),
    register=(
        "- Most lines are **labels**, not sentences: a nav item, a page title, a column header, a "
        "chip, a field label, a button. Keep a label as short as the English is — say what the thing "
        "is or what pressing it does, in your style, and never write a full sentence for one. `Yer "
        "keys`, `Ye Olde Servers`, `The plunder ledger` are all right; `Here lie the keys ye have "
        "lost` is not.\n"
        "- A **button or link** is a command being given: keep the action recognisable (`Scuttle it, "
        "matey`, `Hoist the settings`), because a reader has to act on it.\n"
        "- Two lines may be the **one and the other count of the same sentence**. Carry the count in the "
        "words, as the English does: `1 hull in these waters` / `5 hulls in these waters`. A flourish on "
        "the end of both is not a plural — a page that prints `1 models` is broken however piratey it "
        "sounds.\n"
        "- Match the English's **terminal punctuation**: a label that ends without a full stop gains "
        "none, and a sentence keeps the one it had. Do not add exclamation marks to labels.\n"
        "- **No line may come back as the English it started with**, and not as the English with a "
        "flavour word bolted on either — `Tok/s (live)` and `Tok/s (live), arrr` are both the English "
        "to a reader who asked for another language. Two short lists below say exactly which lines are "
        "excepted, and every other line — label, header, sentence — is re-worded from its first word.\n"
        "- Every line is **copy the page prints**, including the ones that read like a command to you. "
        "`no text` and `cold` are what a cell shows instead of a figure; answer them like the labels "
        "they are, and never leave a line blank.\n"
        "- The copy is usable by someone who does not speak another language — that is the entire "
        "point of this locale, which exists to prove the language switch works. So it has to be "
        "obvious which page you are on and what a control does. English copy is a failure here; so is "
        "copy a reader cannot act on."
    ),
    keep_terms=_PIRATE_KEEP,
    # The measurement headers #498 rules may keep the English plus a flourish. The ids, not a description:
    # the judge exempts by id and the ask prints the list, so both need the same data.
    unit_headers=_PIRATE_UNITS,
    # The lines that name a protocol or a format: answered with the English, and with nothing on the end.
    name_ids=_PIRATE_NAMES,
    # The two units the pirate pass may shorten because the English says the whole thing out. `LLM
    # Router` deliberately has no gloss: a product name is never an abbreviation of the word "router".
    abbreviations={"Tok/s": "tokens per second", "TTFT": "time to first token"},
    # A worked sample of the register, taken from the catalog the author ships rather than from the old
    # word rules: #498 freed it to rename what a label names, so `Servers` here is a rename, not the
    # decoration the generator added. The last two lines are **one plural entry** — the shape a model
    # keeps getting wrong by answering both counts with one sentence — because the only way to show a
    # plural is to show both of them.
    examples=(
        ("Dashboard", "The Captain's Map"),
        ("Servers", "Ye Fleet"),
        ("Your keys", "Yer keys"),
        ("Sign out", "Walk the plank"),
        ("No servers yet.", "No hulls in these waters yet."),
        ("Costs", "The booty"),
        ("Revoke %(name)s?", "Scuttle %(name)s, matey?"),
        ("%(count)s model in these waters", "%(count)s hull in these waters"),
        ("%(count)s models in these waters", "%(count)s hulls in these waters"),
    ),
    header_comment=(
        "# Pirate English (pir) — LLM-AUTHORED by scripts/locale/author.py (#498), from the English\n"
        "# corpus, with every answer checked by code before it was written. Do not hand-edit: re-run\n"
        "# the author and review the diff. An entry with a msgstr and no fuzzy flag is kept as it\n"
        "# stands; anything else is translated again from the message id. The one line a person wrote\n"
        "# by hand, because the author refused it nine times, carries a comment saying so."
    ),
)

# The first *language* this author writes, and the reason the pipeline was built the way it was (#353's
# "the same localisation workflow that something like chinese and other languages will eventually use").
# #533 ruled its brief, #540 its tag, #550 its keep-term tables, #539 its one plural form; #558 ships it.
#
# What this brief does **not** hold is vocabulary. Every word ruling — 服务器, 失败率, 会话保持, the *Kept
# Latin* list, the *Ruled entries* a whole id is answered with — lives in `docs/terminology.md` and reaches
# the model and the judge through `terminology_locale` below (#538). A second copy here would be a second
# answer to keep in step, which is the drift that file exists to prevent.
ZH_HANS = Brief(
    locale=i18n.ZH_HANS_LOCALE,
    language="Simplified Chinese",
    voice=(
        "Simplified Chinese as Mainland China's software writes it: 服务器 not 伺服器, 密钥 not 金鑰, 队列 not "
        "佇列, 登录 not 登入. The register of a Chinese-language cloud console — 阿里云百炼, Kimi 开放平台, 智谱, "
        "DeepSeek, 火山引擎 — addressed to 你, not 您: this is the reader's own machine, not a customer-service "
        "script.\n"
        "Write in the pattern those consoles use, which is also this project's ruling: **translate the concept "
        "noun, keep the identifier**. 限流、配额、会话保持、负载均衡、故障切换、预热、淘汰 are Sinicised even where "
        "English has an obvious dictionary word, while API Key、Token、KV 缓存、P50 stay Latin.\n"
        "Tight, because a header that wraps breaks the table it heads. No exclamation marks. Full-width "
        "punctuation （），。：；？！ and 「」 for quotes; one space between Chinese and Latin text (API 密钥, 3 "
        "个模型); Latin digits always. Never invent a Chinese name for a protocol, a product or a model id."
    ),
    register=(
        "- Most lines are **labels**, not sentences: a nav item, a page title, a column header, a chip, a "
        "field label, a button. Keep one to four characters where Chinese allows (概览, 服务器, 用量, 撤销). "
        "Never write a sentence where the English wrote a label.\n"
        "- A **button or link** is a command being given: 保存, 撤销, 退出登录 — the verb alone, never "
        "请点击保存.\n"
        "- A **chip or status pill** names a state, not a judgement: 排队中, 空闲, 不支持, 已降级.\n"
        "- A **column header** names the quantity, translates the quantity word, and keeps the unit Latin: "
        "平均 TTFT (ms), 24 小时总计 Tokens, 输出 Tokens.\n"
        "- A **tooltip or sentence** is a full sentence: shorter than the English, every number and every "
        "fact kept, and no fact added. Chinese says in eight characters what English says in twenty — take "
        "the shorter shape rather than translating word for word.\n"
        "- Match the English's **terminal punctuation**: a label gains no 。, a sentence keeps its own, and "
        "a question ends in ？.\n"
        "- **Plurals are not a thing to translate.** This catalog has one plural form: 最近 %(n)s 小时 is "
        "correct for one hour and for nine. Carry the count in the placeholder, never in a 们 or a 个 bolted "
        "onto a word the English left singular.\n"
        "- **Two kinds of quoted word, and they go opposite ways.** When the English quotes what its own UI "
        "prints — the chip reads “ready” — that quoted word has a translation, so write it in 「」 in "
        "Chinese: 「就绪」. When the English writes a **backquoted** literal — `queue_full`, `sk-lr-…`, "
        "`/v1/messages`, an environment variable — it is bytes the router prints or accepts, so it comes "
        "back unchanged.\n"
        "- Every line is **copy the page prints**, including the ones that read like a command to you. "
        "`no text` and `cold` are what a cell shows instead of a figure; answer them like the labels they "
        "are (无文本, 冷启动), and never leave a line blank or hand back the English you were given.\n"
        "- **Never write a digit the English did not print.** A sentence that says \"a zero means\" says "
        "零, not `0`: the number a page shows comes from a placeholder, and one you wrote yourself is a "
        "figure the router never measured.\n"
        "- `Tokens` / `Token` stay Latin **only** where the line names a metered figure a Latin column header "
        "names — 输出 Tokens, 输入 Tokens, 总计 Tokens. Every other mention of a token is 令牌, including the "
        "thresholds and counts a tooltip explains, and a credential is always 令牌.\n"
        "- Some words are ruled **not to be used at all** here — 词元, 机群, 仪表盘 for the landing page, "
        "会话粘滞, 能力缺失, 驱逐 for cache eviction, 容灾 for per-request failover, 端点, 速率限制 as a headline, "
        "均值 where the English says average or avg. "
        "The list is part of the rulings below, and a banned word is not a synonym a reviewer would accept."
    ),
    # No vocabulary here, on purpose: `keep_terms` is where a brief that is *not* ruled in the guide keeps
    # its own words, and every word this locale keeps Latin is ruled in *Kept Latin* instead, which
    # `terminology.Guide.keeps_for` hands to the judge on every line (#538, #550). An empty list here is the
    # statement that this locale has no second list.
    keep_terms=frozenset(),
    # The kept units the author may *shorten*, because the English said the whole thing out: a tooltip that
    # writes "tokens per second" may answer 每秒 Tokens or `Tok/s`, and both name the same figure. Only these
    # three, and only where the English spells them out — `Brief.may_introduce` refuses an abbreviation the
    # English never said, exactly as it refuses a product name appearing out of nowhere.
    abbreviations={"Tok/s": "tokens per second", "tok/s": "tokens per second",
                   "TTFT": "time to first token", "Mtok": "per million tokens"},
    # **Empty for Chinese**, and that is a decision rather than an omission. Pirate takes the permission on
    # 27 measurement headers because its flavour is a tail on the English (`Tok/s avg, arrr`); Chinese
    # translates the quantity word and keeps only the unit — 平均 Tok/s — which needs no exemption from a
    # rule against handing the English back. If a header ever has to stay whole, it joins this list by id.
    unit_headers=frozenset(),
    # The ids whose answer *is* the Latin name: the two API shapes the router speaks, a duration format with
    # no word in it, and the bare `ID` column header the ecosystem prints as a name (#561's ruling, comment
    # 23256 — 阿里云百炼 writes 请求 ID and DeepSeek keeps `Request ID`). A Chinese page that renames
    # `Anthropic Messages` names a protocol the router does not speak. Everything else — including `API key`,
    # `Engine URL` and every header beside these — is translated, with the identifier kept inside it.
    name_ids=frozenset({"OpenAI /v1", "Anthropic Messages", "%(seconds)ss", "ID"}),
    # `docs/terminology.md` is this locale's vocabulary: the model is given it, and the judge enforces it.
    terminology_locale=i18n.ZH_HANS_LOCALE,
    examples=(
        ("Dashboard", "概览"),
        ("Servers", "服务器"),
        ("Your keys", "你的密钥"),
        ("Sign out", "退出登录"),
        ("Error rate", "失败率"),
        ("Avg TTFT (ms)", "平均 TTFT (ms)"),
        ("Conversation residency", "会话保持"),
        ("Revoke %(name)s?", "撤销 %(name)s？"),
        ("No servers yet.", "这里还没有服务器。"),
        ("no text", "无文本"),
        ("Needs %(need)s served requests in %(bounds)s before an average is worth showing — this group has "
         "%(have)s.",
         "在 %(bounds)s 内先要有 %(need)s 个已服务的请求，平均值才值得显示 —— 此组当前有 %(have)s 个。"),
        ("Each served request generated at least %(tokens)s tokens.",
         "每个已服务的请求至少生成 %(tokens)s 令牌。"),
        ("Every windowed column below covers the last <strong>%(hours)s h</strong>.",
         "下方所有窗口列的数据范围均为最近 <strong>%(hours)s h</strong>。"),
    ),
    header_comment=(
        "# Simplified Chinese (zh-Hans) — authored by scripts/locale/author.py (#558) from the English\n"
        "# corpus: the model writes the prose, an id docs/terminology.md rules word for word is written\n"
        "# from that ruling, and every answer is checked by code before it is written (#538). Do not\n"
        "# hand-edit: re-run the author and review the diff. An entry with a msgstr and no fuzzy flag is\n"
        "# kept as it stands; anything else is translated again from the message id. One plural form\n"
        "# (`nplurals=1; plural=0;`, #539): Chinese says 最近 1 小时 and 最近 9 小时 with the same words.\n"
        "# What is not answered yet renders as English, and the page says so rather than hiding it."
    ),
)

# Pirate proves the pipeline; `zh-Hans` is the language it was built for. A locale with no entry here is a
# person's catalog, and `sync` still merges new ids into it.
BRIEFS: dict[str, Brief] = {PIRATE.locale: PIRATE, ZH_HANS.locale: ZH_HANS}


def brief_for(locale: str) -> Brief | None:
    """The brief this locale is authored from, or None when a person is its author."""
    return BRIEFS.get(locale)
