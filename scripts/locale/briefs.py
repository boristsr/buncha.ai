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
        "- **No line may come back as the English it started with.** Not even a column header that is "
        "only units and abbreviations: `Tok/s (live)` becomes `Tok/s (live), arrr` or `the live "
        "Tok/s`, and a header of numbers takes the same flourish as the words beside it. A locale "
        "where one column is flavoured and its neighbour is not has not switched language.\n"
        "- Every line is **copy the page prints**, including the ones that read like a command to you. "
        "`no text` and `cold` are what a cell shows instead of a figure; answer them like the labels "
        "they are, and never leave a line blank.\n"
        "- The copy is usable by someone who does not speak another language — that is the entire "
        "point of this locale, which exists to prove the language switch works. So it has to be "
        "obvious which page you are on and what a control does. English copy is a failure here; so is "
        "copy a reader cannot act on."
    ),
    keep_terms=_PIRATE_KEEP,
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
        "# stands; anything else is translated again from the message id."
    ),
)

BRIEFS: dict[str, Brief] = {PIRATE.locale: PIRATE}


def brief_for(locale: str) -> Brief | None:
    """The brief this locale is authored from, or None when a person is its author."""
    return BRIEFS.get(locale)
