"""Declared locale gaps: copy this build shows in English because it has no message id yet (#546).

`scripts/locale` reports coverage over the ids extraction found, so a catalog can read 100 % while a page
still prints English — because the English on that page was never an id. #543 measured the residue on this
build: 115 setting labels and 9,285 words of help prose in `settings_catalog.py`, 91 flash strings in route
handlers, 38 bare `title="…"` tooltips in templates, plus the hint strings in `names.py` and the graph
labels `static/dashboard.js` writes. No catalog can reach any of it, and no coverage number will ever
mention it.

This module is the declaration of that residue, and it lives on the product side on purpose: the page and
the guard read the **same** table, so a template cannot claim a gap the guard does not know about, and the
guard cannot permit a gap the page has not admitted to the reader. A declaration is a ceiling, not a
licence — `scripts/locale/page_gaps.py` refuses *more* Latin than was declared (new unwrapped copy is
caught even inside a region somebody has already given up on) and refuses a declaration whose English is
gone (a stale claim). Each entry names the ticket that decided it, which is the half a reviewer reads, and
each shrinks to nothing as #543's commits wrap the copy.

The three kinds of exemption stay separate on purpose (#544's follow-up, comment 15751): the guide's
*Kept Latin* words and *Kept shapes* rules say what a **word** or a **form** is in any language;
`PRINTED_VALUES` below says what the **product itself prints**; and this file's gaps say what the
**catalog still lacks**. Merging the last into the first is how a missing translation hides behind "this
is a proper noun", which is the lie #388 was filed for.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Final

from . import models

# Values the router stores and its APIs return that are not `enum` members, so a guard cannot derive them
# by reflection. Each is named where the product documents it, and a value the product no longer defines
# is a gap the guard should notice: `docs/routing.md`'s ledger table is the source for the pin states, and
# `unset` is what `settings_catalog` prints for a setting nobody set.
PRINTED_VALUES: Final[frozenset[str]] = frozenset({
    "hit", "created", "renewed", "sticky",  # `RequestLog.pin_state` (`docs/routing.md` §the ledger table)
    "unset",  # a setting or a stored price with no value in it
    "true", "false",  # a JSON boolean, as the API and the setting picker spell it
})


def enum_values() -> frozenset[str]:
    """Every value the router's own enums define — the strings its APIs and its tables print.

    Read from `buncha_ai.models` rather than written out, so a value that stops existing stops being
    exempt: `ready`, `degraded`, `tunnel`, `blocklist`, `fastest` are exempt because the product defines
    them, not because somebody listed them. A *word* that happens to spell one of them inside a sentence is
    still copy, and `scripts/locale/page_gaps.py` enforces that split.
    """
    out: set[str] = set()
    for member in vars(models).values():
        if isinstance(member, type) and issubclass(member, enum.Enum) and member.__module__ == __package__ + ".models":
            out.update(str(one.value) for one in member)
    return frozenset(out)


@dataclass(frozen=True)
class Gap:
    """One admitted translation gap: where it sits, how much Latin it holds, and who decided it.

    ``name`` is what a failure message and a reviewer read. ``contexts`` name the markup regions the gap
    covers — `div.stat[title]`, `small.hint`, `td` — which is stable across copy edits and disappears when
    #543 wraps the copy; a context also covers its own spellings, so `button.tip` covers
    `button.tip[data-tip]` and `button.tip[aria-label]`. ``max_words`` is the ceiling on the Latin words the
    guard counts there, set from what the page measured with #546's fixture world and rounded up enough that
    rewording existing copy costs nothing while adding a sentence costs an edit here. ``reason`` names the
    ticket or ruling that decided this English stands.
    """

    name: str
    contexts: tuple[str, ...]
    max_words: int
    reason: str


# Copy every page carries, declared once rather than thirteen times.
SHARED_GAPS: Final[tuple[Gap, ...]] = (
    Gap("theme control label", ("button.theme-toggle",), 3,
        "the control's wording is written by `static/base.js`, which has no catalog access (#543)"),
    # A flash is `base.html`'s `div.flash`; a route handler's refusal that a page prints inline — the account
    # rules on the Profile page — arrives in the same shape with a `p` and its own tone class. Both are the
    # same corpus: Python strings that never became message ids.
    Gap("flash message", ("div.flash", "p.flash"), 60,
        "the 91 `message=` strings route handlers pass to `add_flash` are Python literals (#543)"),
)

# Per-page residue, measured on the #546 fixture world rather than described. The ceilings are that
# measurement rounded up; each one names the source the copy has to leave.
PAGE_GAPS: Final[dict[str, tuple[Gap, ...]]] = {
    "dashboard.html": (
        Gap("stat tile tooltips", ("div.stat[title]",), 640,
            "the tiles' explanatory tooltips are bare `title=\"…\"` attributes (#543)"),
        Gap("table header tooltips", ("th",), 380,
            "column headers explain themselves in bare `title=\"…\"` attributes (#543)"),
        Gap("graph labels", ("svg[aria-label]", "text.graph-peak", "text.graph-axis"), 30,
            "the in-plot labels are written by `static/dashboard.js`, and the no-JS fallback beside it is "
            "template markup with no id (#543)"),
        Gap("graph hover tooltips", ("rect.graph-hover",), 340,
            "the per-minute hover strip's explanation is built in both renderers — `admin/web.py` for the "
            "first paint and `static/dashboard.js` for every poll — and scripts have no catalog access, so "
            "the strip is English under every locale; the same text sits in `data-tip` and `title` on one "
            "strip, so it counts twice, as the settings badges' does (#543)"),
    ),
    "analytics.html": (
        Gap("window phrases", ("span.muted", "p.muted"), 30,
            "`admin/web.py` builds the period sentence (\"in the last 24 hours\") as a Python string (#543)"),
    ),
    "servers.html": (
        Gap("capability probe hint", ("span.tag", "p.hint"), 210,
            "the probe-never-ran explanation is assembled in `admin/web.py` (#543). #1203's fixture grew "
            "this ceiling by one card: a verified peer's catalog row is a server row, so the Servers page "
            "prints the same Python hint for the machine another account federates with."),
        Gap("name field hint", ("input[title]", "small.hint"), 45,
            "`names.SLUG_HINT` is a Python string shown in the field's tooltip (#543; #814 moved it "
            "out of the hint line — the line is one sentence under the one-line ruling)"),
    ),
    "virtual.html": (
        Gap("name field hint", ("input[title]", "small.hint"), 30,
            "`names.SLUG_HINT` again, on the profile form (#543)"),
        # #992/#1056: each editable pool card and the create form now include the shared
        # `_param_fields.html` editor, whose labels and capability hints are the same Python
        # dictionaries `model_params.html` already declares above (#543).
        Gap("parameter field hints", ("button.tip",), 130,
            "the capability hints in `capabilities.CAPABILITY_FIELDS` (#543)"),
        Gap("parameter labels", ("span.params-label",), 25,
            "the same dictionaries' field labels (#543)"),
    ),
    # #1203: the Peers page prints two sentences it cannot supply itself, because the REST door owns them:
    # a handle that is not a slug and a plain-HTTP address are refused in `admin/peering.py`'s words, and a
    # page that reworded either would say one thing and enforce another (#660's rule). Both show twice —
    # under the invite field and in the card's tooltip — which is why the measurement is larger than the
    # two sentences look.
    "peers.html": (
        Gap("handle and address hints", ("input[title]", "small.hint"), 90,
            "`peering.HANDLE_HINT` and `peering.HTTPS_HINT` are Python strings shown on the invite form "
            "and in the card's address tooltip (#1203, #543)"),
    ),
    "keys.html": (
        # 2026-12-12, #710: measured 278 on the fixture world after the Waiting column's header tooltip
        # was added — it explains the three readings of `waiting_bound` (`inherits`, `unbounded`, a
        # number), which is the sentence an operator needs before changing someone's line depth.
        # 2026-12-15, #823: measured 322 after the Priority header tooltip grew by 32 words to say the
        # owner can change the tier after minting without a remint.
        Gap("key table header tooltips", ("th",), 322,
            "bare `title=\"…\"` attributes on the key table (#543)"),
    ),
    # The per-tool instructions are `admin/snippets.py`'s own strings, and the headings name the tool each
    # snippet is for. Whether a third-party product name belongs in the guide's *Kept Latin* table — beside
    # `LM Studio` and `vLLM`, which are ruled kept for the same reason — is #538's open question, so they are
    # declared here rather than exempted by a word list nobody ruled.
    "keys_config.html": (
        Gap("client snippet help", ("p.muted",), 275,
            "the instruction paragraph under each snippet is a `admin/snippets.py` string (#543; "
            "#721 added the two sentences telling the reader the model list is a snapshot)"),
        Gap("client recipe headings", ("h3",), 16,
            "the headings are the tools the snippets are for (`OpenCode v2`, `Codex CLI`, `Claude Code`, "
            "`Open WebUI`); #538 has not ruled whether a vendor name joins *Kept Latin*"),
    ),
    "settings.html": (
        Gap("setting help prose", ("button.tip",), 25_464,
            "the 123 help strings in `settings_catalog.py`; the same text sits in `title` and `data-tip` on "
            "one button, so it counts twice (#543). Measured 20,596 words: #718's cooldown report grew this "
            "region by 253 words of prose in commit 2 (the five strings now say a refusal is attributed from "
            "`admission_note` and what the report reads per machine) and 26 more in commit 3 (the two windows "
            "with no ledger row are read from counters in the process). Neither commit raised this ceiling "
            "when it landed, so the page sat 236 words past its own declaration until this line moved. "
            "Measured 20,740 after #642's tooltip came back: the per-key queue depth's help said nothing "
            "about the refusal this setting causes, because its commit hand-edited the generated table "
            "instead of the catalogue, and the tooltip lost the sentence the document kept — that a per-key "
            "queue-full answer carries no `Retry-After`, and that `queue_bound` records which of the two "
            "depths spoke. Measured 20,904 after #643: the pin-flip window's help now says it holds the pin "
            "as well as the verdict, and that the pin can name a machine the client is not being served on "
            "during the window — the cost the ruling accepted, which an operator tuning the number cannot "
            "be left to discover from the routing source. Measured 20,956 after #690: residency "
            "enforcement's help now names the endpoints it is never asked of, because a speech or "
            "image request answers once and has no next turn to keep warm for. Measured 21,054 after "
            "#629: `conv_ttl_s`'s help now says the residency hold spares a conversation from this "
            "idle window as well as the registry's ceiling, which is the ruling's cost an operator "
            "tuning the number has to be told about rather than infer. Measured 21,281 after #443: "
            "`trust_forwarded_for`'s one-line switch became `trusted_proxy_cidrs`, an address list "
            "whose help has to say what a listed peer buys and what an unlisted one does not, "
            "because a wrong entry means the request log names one address again. Measured 21,645 after "
            "#452: the sign-up guard gained its deployment-wide half, so two help strings were added — the "
            "budget, whose help has to say it is keyed on no address (otherwise an operator reads "
            "another rate limit and wonders why the first one did not hold), and the wait cap beside it. "
            "Measured 21,905 after #793: the guards card gained the identify door's per-account bound, "
            "and its help has to say the charge lands before the lookup and a match pays it back — a cap "
            "that silently refunds would otherwise read as a cap that does not apply. Measured 21,937 "
            "after #668: the residency reply minimum is `conv_residency_min_replies` now, and its "
            "help names the retired spelling — the one place the page tells an operator that the "
            "knob they saved under a name that no longer exists is this control — while the "
            "window's and the grace's help cross-reference it by its longer new name. Measured "
            "22,375 after #714: the residency card gained the machine owner's own think-gap, and its help "
            "has to say which side of the account boundary lengthens and which does not — otherwise an "
            "operator reads a general grace increase and wonders why their own two conversations still "
            "evict each other — and keeps the pair with `Residency borrower cap` visible, one bound in "
            "waiting and the other in recomputation. Measured 22,870 after #616: the queueing card gained "
            "`Total request timeout`, and its help has to say it bounds the *sum* of the queue wait and "
            "every attempt rather than being a third queue window — an operator who reads it as one sets it "
            "below `Queue wait timeout` and gets a refusal they cannot attribute — and names the two things "
            "the ruling guarantees, that a failover is never shortened and an answer that has begun is "
            "never cut. Measured 23,066 after #633: the chain shadow's help now has to say it writes two "
            "populations and how to tell them apart — a row with no parent verdict names an *inferred* "
            "holder rather than one its caller declared, and its queue wait is the caller's own, not the "
            "holder's — because an operator reading the ledger after this widened would otherwise price a "
            "conversation the router guessed as though a client had vouched for it, which is the one "
            "misreading the widening makes possible. Measured 23,186 after #613: the read window's help "
            "now states what the ruled classification means at the knob — a wait that runs out before "
            "the engine has begun is recorded and answered as `upstream_timeout` and charges the "
            "machine nothing, while a stall after the answer has begun stays its fault — because an "
            "operator raising this timeout to stop refusals cannot be expected to read the routing "
            "source to learn which of their servers those refusals were ever blaming. Measured 23,298 after "
            "#466: the residency enforce ratio's help now says the price test is asked of every class of "
            "hold, including one whose resident is still generating, and that a refusal in that class queues "
            "the arrival behind the turn instead of cutting it off — because the sentence an operator needs "
            "before turning this knob on is what the knob will start refusing, and #466's ruling is exactly "
            "that the class it now refuses is the expensive one. Measured 23,502 after #877: `Total request "
            "timeout`'s help now says a realtime turn is bounded once each rather than once per connection, "
            "which is the difference between an hour of patience and an hour for the whole of a long "
            "conversation, and the first thing an operator holding `/v1/realtime` sessions needs before "
            "moving this number at all. Note that the page reached this commit already 36 words past "
            "its own declaration — the entry above claimed 23,298 while the fixture measured 23,436 — so this "
            "line moves to the new measurement and the unclaimed words are credited here rather than "
            "reconstructed ticket by ticket. Measured 23,582 after #535: the queue's two help strings now "
            "speak in fleet terms, which is the ruling's ¶2 — `Queue wait timeout`'s help replaces the claim "
            "that the wait is for a slot on a chosen server with one clock per request that any machine it "
            "may run on ends, and `Per-key queue depth`'s compares its refusal with the fleet depth rather "
            "than with a full server, since SPEC-R1 retired the per-machine cap. The old wording was not "
            "merely dated: it argued against the knob it describes, because an operator who believes only one "
            "machine can end a wait will not raise the window that bounds every machine's. Measured 23,790 "
            "after #864: the pin-flip window's help stops sending the operator to `suppressed_rate` alone. "
            "That rate is `None` for as long as a fleet where each model lives on one server exists — the "
            "shape the live fleet has — and both of its documented readings mean something other than "
            "absent, so the help now names the split of `no_alt` the same report prints and says what a "
            "`None` is: the window never asked, not the window never used. Measured 24,372 after #381: the "
             "warm-handoff card gained `warm_wait_enforce_enabled`, and its help has to say what "
             "turning one switch on starts deciding — that a machine the rotation cooldown was about "
             "to pass over may instead keep the request in its own queue — and what it does not "
             "decide: the grace window and both cooldown windows are untouched, the wait compared is "
             "the rest of that hold rather than a drain estimate, and a request with no instrumented "
             "conversation is deferred exactly as it was. A knob that moves a request onto a queue on "
             "the strength of two estimates is the kind an operator has to be able to read the "
             "consequence of on the card, not from the routing source. Measured 24,468 after #951: the two "
              "deployment-card strings gained the sentence that says *when* they are checked — the image "
              "must be an image reference and the name a Docker-legal one, refused at the save rather "
              "than stored — because both values are printed inside the `docker run` command the page "
              "hands over to paste, and a reader who could type anything into them needs to be told the "
              "card will not take them. Measured 24,990 after #955: Gotify's URL and app token gained "
              "the two rules that bind them — an address in the always-blocked set is refused at the "
              "save, and a URL move to another host has to carry the token — because a reader who edits "
              "one of those boxes has to learn the pair from the card rather than from a refusal that "
              "names a key they did not touch. Measured 24,748 after #954: the guards card gained the password "
              "re-verification bound, and its help has to say the charge lands before the comparison and "
              "a match pays it back, and that a refused attempt never runs Argon2 at all — the two facts "
              "that make this cap a bound on the router's CPU rather than a mysterious 429 on a form an "
              "operator is filling in correctly. Measured 25,102 after #965 and #1008: "
              "`trusted_proxy_cidrs`'s help now says every X-Forwarded-For header is one chain, and "
              "`public_url`'s help now names the shell characters the write door refuses because the "
              "Claude Code card prints the value as an unquoted argument. Measured 25,169 after "
              "#1023: `pending_signup_expiry_days` adds its help string to the retention card. "
              "Measured 25,278 after #1039: `tunnel_memory_limit` and `tunnel_cpus` add their two "
              "help strings to the tunnel container card. Measured 25,376 after #1124: "
              "`conv_telemetry_enabled`'s help now says the identification it records is what "
              "conversation pins and the residency rule both key on — the sentence it replaces, "
              "\"nothing in routing reads it\", went stale with #868's pins and #439's residency, "
              "and a tooltip that denies a reader's reason to turn the control on is worse than "
              "none. Measured 25,464 after #1132: `trusted_proxy_cidrs`'s help now says the "
              "address to name is where the proxy's connections arrive from — loopback on the "
              "host network, the Docker bridge gateway through a published port — because the "
              "127.0.0.1/32 example it carried names an address the published-port shape never "
              "sees as the peer: Docker's userland proxy rewrites host-local connections to the "
              "gateway, so that entry trusts nothing and the request log keeps naming one "
              "address for every caller (measured 2026-12-24)."),
        Gap("setting labels", ("td", "strong"), 500,
            "`SETTING_LABELS` in `settings_catalog.py`, which `settings.html` prints raw (#543)"),
        Gap("section heads and page prose", ("p.muted", "span.muted", "h2", "h3.settings-subhead",
                                             "div.muted"), 978,
            "section names and descriptions assembled with the setting list in `admin/web.py` (#543; "
            "#452 added the clause saying what the whole router will accept for the sign-up form, on "
            "the card that now carries that budget; #793 lengthened the guards card's paragraph by the "
            "clause naming the identify door's per-account bound; #954 lengthened it again by the one "
            "naming the password re-verification bound — the card holds both caps on authenticated "
            "doors, so a reader who has read one must not assume it covers the other; measured 978 "
            "after #1023's pending_signup_expiry_days setting row)"),
    ),
    "users.html": (
        Gap("account form hints", ("input[title]", "small.hint"), 35,
            "`names.SLUG_HINT` and the username length rule, both Python strings (#543)"),
    ),
    # The deletion warning is *half* translated copy: the sentence around it is a message id, and the consequence
    # inside it is `admin/web.py`'s constant passed as a template variable. A catalog can therefore report the id
    # answered while the page still prints the English that was interpolated into it — the shape #388 was filed
    # against, arriving through an argument rather than a missing entry.
    "signup.html": (
        Gap("account form hints", ("input[title]", "small.hint"), 40,
            "`names.SLUG_HINT` and the username and password length rules, all Python strings (#543)"),
        Gap("account deletion warning", ("p.muted",), 60,
            "`admin/web.py`'s `erase_consequence`, interpolated into a message id the catalog does answer (#543)"),
    ),
    "model_params.html": (
        Gap("parameter field hints", ("button.tip",), 130,
            "the capability hints in `capabilities.CAPABILITY_FIELDS` (#543)"),
        Gap("parameter labels", ("span.params-label",), 25,
            "the same dictionaries' field labels (#543)"),
    ),
}


def gaps_for(template: str) -> tuple[Gap, ...]:
    """Every gap this page declares: the shared ones, plus the ones named for this template."""
    return SHARED_GAPS + PAGE_GAPS.get(template, ())


def covers(gap: Gap, context: str) -> bool:
    """Whether a declaration's region is this text's region, or a region above it.

    `td` covers `td.muted`; `button.tip` covers `button.tip[data-tip]`. A declaration names the element
    rather than every class and attribute spelling it appears with, which is what keeps the table short
    enough for a person to review.
    """
    return any(context == one or context.startswith(f"{one}[") or context.startswith(f"{one}.")
               for one in gap.contexts)


# The class a page writes when it admits part of itself is untranslated, and the class the guard requires.
# One constant, because the page and the guard are looking at the same sentence: `base.html` writes it, and
# `scripts/locale/page_gaps.py` refuses a page that declares a gap without showing it. A gap only the guard
# can see is a page claiming it is translated, which is the claim #388 was filed against. The sentence is a
# catalog id, so the notice itself has to be translated like everything else on the page.
NOTICE_CLASS: Final[str] = "locale-gap-notice"
