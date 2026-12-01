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

from llm_router import i18n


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
    # It is also the list a real language needs first. A `zh-Hans` catalog keeps `LLM Router`, model ids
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
# matches the header against the figure under it and against the request log; `LLM Router` is the
# product's name. Pirate rewrites almost everything, so the list is short — but it is the same shape
# a `zh-Hans` brief will need a long version of, which is why it exists here at all.
_PIRATE_KEEP: frozenset[str] = frozenset({"Tok/s", "TTFT", "LLM Router"})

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

BRIEFS: dict[str, Brief] = {PIRATE.locale: PIRATE}


def brief_for(locale: str) -> Brief | None:
    """The brief this locale is authored from, or None when a person is its author."""
    return BRIEFS.get(locale)
