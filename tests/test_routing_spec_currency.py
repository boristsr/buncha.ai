"""The ids shared by the design documents, the corpus and the live guard have to agree (#467, #474).

Three artefacts name the same rule: an entry in the design contract, a test in the simulated-fleet corpus
(#468), and a check in the live guard (#469). #474 split the contract in two, because one file was doing
both jobs badly: `docs/routing-principles.md` carries the **rules** — the maintainer's rulings, short enough
to quote from memory — and `docs/routing-spec.md` carries **status and evidence** for each of them. A reader
who hits a red `SPEC-Q1` should find what was ruled in one place and what the fleet is doing about it in the
other, and the id is what makes that walk possible. `docs/routing.md` is pinned by
`tests/test_docs_currency.py`; this file does the same job for the design contract, on the facts derivable
from the code: **which ids exist, whether the two contract files agree, and whether each claim names
something real.**

What is *not* guarded is the content of the rulings. A ruling is the maintainer's words, and no test can tell
whether the file quotes them truly; that is a review question, and each entry cites the ticket its wording
came from so it can be checked against the source.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PRINCIPLES = REPO / "docs" / "routing-principles.md"
SPEC = REPO / "docs" / "routing-spec.md"
ROUTING = REPO / "docs" / "routing.md"
CORPUS = sorted((REPO / "tests").glob("test_design_*.py"))
GUARD = REPO / "scripts" / "queue_guard.py"

# The facet letters the contract declares. An id outside this vocabulary is a new facet somebody invented
# without writing down what it means.
FACETS = "QPMCRSHFE"
ID_RE = re.compile(r"SPEC-[" + FACETS + r"]\d+")
ENTRY_RE = re.compile(r"^#{2,3} (SPEC-[" + FACETS + r"]\d+)", re.MULTILINE)
# Any heading ends an entry. Without this, the last `###` of a section would swallow the whole next section
# — which is how a facet preamble or the closing catalogue got counted as part of `SPEC-E5`.
HEADING_RE = re.compile(r"^#{2,3} ", re.MULTILINE)
STATUS_RE = re.compile(r"\*\*Status:\*\* (implemented|partial|not built|contradicted|decision pending)")
# The fields every status entry must carry. `Today` is what makes the distance between intent and code
# checkable; `Proves it` is what stops an entry becoming an aspiration; `Rule` is the link that keeps the
# two contract files one contract instead of two competing ones.
FIELDS = ("**Rule.**", "**Status:**", "**Today.**", "**Proves it.**")
# Any `tests/x.py::test_y` a document names — a design test, a corpus control, or a witness.
NAMED_TEST_RE = re.compile(r"tests/(test_\w+\.py)::(test_\w+)")
# `docs/routing.md` §11, the current-state policy list. Its two id-less bullets are the rules #474 lists as
# binding but uncitable, because they shape what the router records and stores, not what it dispatches.
SECTION_11 = "## 11. Rules that are policy, not tuning"
IDLESS_POLICIES = (
    "* The engine-address guard is a **standing check on the health cadence**, not a save-time-only one",
    "* A router-authored row is excluded from traffic aggregates and shown as the router's work (#334).",
    # #523's ruling of 2026-11-29: what may become a model row is storage and admission, not dispatch, so
    # like the two above it is guarded by its own implementation tests (`tests/test_audio_engines.py`)
    # and catalogued in the principles file under "Also binding".
    "* A model row is either the engine's own claim or the router's, and says which (#523, ruled by the",
)
# The concision budget for a principle: a rule that cannot be read in one breath is a status entry that
# wandered into the wrong file. The measured budget today is 7 lines / 623 chars (SPEC-C1).
PRINCIPLE_MAX_LINES = 8
PRINCIPLE_MAX_CHARS = 900


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _entries(doc: str) -> dict[str, str]:
    """Each `SPEC-*` heading mapped to its own text, ending at the next heading of any level."""
    heads = list(HEADING_RE.finditer(doc))
    out: dict[str, str] = {}
    for i, head in enumerate(heads):
        match = ENTRY_RE.match(doc[head.start():])
        if not match:
            continue
        end = heads[i + 1].start() if i + 1 < len(heads) else len(doc)
        out[match.group(1)] = doc[head.start():end]
    return out


def spec_entries(text: str | None = None) -> dict[str, str]:
    """The status file's entries: id -> that entry's text."""
    return _entries(_text(SPEC) if text is None else text)


def principle_entries(text: str | None = None) -> dict[str, str]:
    """The same walk over the rules file: one entry per ruled principle."""
    return _entries(_text(PRINCIPLES) if text is None else text)


def proven_ids() -> set[str]:
    """Ids the corpus tests or the live guard actually carry."""
    found: set[str] = set()
    for path in (*CORPUS, GUARD):
        found |= set(ID_RE.findall(_text(path)))
    return found


# --------------------------------------------------------------------------- the guards
def test_both_contract_files_exist_and_declare_their_relation() -> None:
    """#467: the intent contract lives in git, next to the current-state one; #474 split it in two.

    `docs/routing.md` says what happens; #309 says why; the principles file says what was ruled; the spec
    file says whether the code does it. Each file has to say which of those it is, or the four become
    competing sources of truth — which is the shape #474's finding describes.
    """
    assert PRINCIPLES.exists(), "docs/routing-principles.md is gone: the ruled principles have nowhere to live"
    assert SPEC.exists(), "docs/routing-spec.md is gone: the status and evidence have nowhere to live"

    principles = _text(PRINCIPLES)
    assert "routing.md" in principles and "#309" in principles and "routing-spec.md" in principles, (
        "the principles file must say where status, evidence and decision history live, or a reader cannot "
        "tell a ruled statement from a measured one"
    )
    assert re.search(r"^#{2,3} Facets", principles, re.MULTILINE), (
        "the facet letters are what make an id readable (`C` is conversation, `M` is model); without the "
        "table, `SPEC-C1` and `SPEC-M1` are noise"
    )
    assert "**Decides:**" in principles, (
        "a principle exists to settle an edge case, and naming the case it settles is what distinguishes a "
        "rule from a wish"
    )

    spec = _text(SPEC)
    assert "routing.md" in spec and "#309" in spec and "routing-principles.md" in spec, (
        "the status file must point at the current state, the decision log, and the rules it is grading"
    )
    assert re.search(r"^### Facets", spec, re.MULTILINE), "the spec file lost its facet table"
    assert "not a second current-state document" in spec.lower(), (
        "the spec file must disclaim precedence over docs/routing.md, because its `Today` lines describe "
        "code they do not track"
    )


def test_the_two_contract_files_carry_the_same_ids() -> None:
    """One contract, two files: a rule with no status entry, or a status entry for a rule nobody wrote.

    This is the direction #474's finding names: `docs/routing.md` §11 carried 25 decisions, 17 of them with
    no id at all, so they could not be cited from a red test, a guard verdict or a ticket. A decision that
    deserves a name gets one in both files, in the same facet.
    """
    ruled = set(principle_entries())
    graded = set(spec_entries())
    assert ruled == graded, (
        f"the contracts disagree: ruled only {sorted(ruled - graded)}; status only {sorted(graded - ruled)}"
    )


def test_every_id_the_corpus_and_the_guard_carry_has_an_entry() -> None:
    """A test or a check named `SPEC-X` without an entry is a rule nobody wrote down.

    This is the direction that drifts first: a corpus is extended with a new id, or the guard grows a
    check, and the contract never hears about it. Then the id's failure text points at a document that
    does not contain the rule, which is worse than having no id at all.
    """
    entries = spec_entries()
    assert entries, "no SPEC entries in docs/routing-spec.md — the guard below would be vacuous"
    missing = sorted(proven_ids() - set(entries))
    assert missing == [], f"tests or checks carry spec ids the design contract never states: {missing}"


def test_every_entry_names_a_proof_a_witness_or_says_what_is_missing() -> None:
    """An entry is a testable claim, an existing test that keeps the behaviour from breaking, or it says
    which ticket is holding it instead.

    Four shapes are acceptable, in decreasing strength. A ruled entry names the design-corpus test and the
    live check. An entry whose behaviour is guarded but whose design is not — most of the `E` facet, and the
    rules that landed before they were written down — names a **witness**: a real test in the repo, checked
    below to exist, and says the word *witness* so a reader is not misled into thinking the design is proven.
    A residency entry that no test can reach yet names the ticket that measures it (#446, #465, #466 are
    measurements, not implementations). An entry pretending otherwise would invent a proof.
    """
    unproven = []
    for spec_id, body in sorted(spec_entries().items()):
        has_design_test = bool(re.search(r"tests/test_design_\w+\.py::test_\w+", body))
        has_guard = "queue_guard" in body
        has_witness = bool(NAMED_TEST_RE.search(body)) and "itness" in body
        admits_open = "decision pending" in body or "by measurement" in body or "Nothing yet" in body
        cites_ticket = re.search(r"#\d{3}", body) is not None
        if not (has_design_test or has_guard or has_witness or (admits_open and cites_ticket)):
            unproven.append(spec_id)
    assert unproven == [], (
        f"spec entries with no design test, no live check, no labelled witness, and no open ticket: {unproven}"
    )


def test_every_named_test_exists() -> None:
    """A proof that names a test which does not exist is worse than no proof.

    The witness shape above is the weakest of the three, so it is the one a reader is most likely to skim:
    the name has to resolve to a real `def test_…` in a real file, or a status entry is vouching for a
    guarantee nobody wrote.
    """
    missing = []
    for doc in (PRINCIPLES, SPEC):
        for name, test in NAMED_TEST_RE.findall(_text(doc)):
            path = REPO / "tests" / name
            if not path.exists():
                missing.append(f"{name}::{test} (no such file)")
            elif not re.search(r"^(?:async )?def " + test + r"\b", _text(path), re.MULTILINE):
                missing.append(f"{name}::{test} (no such test in {name})")
    assert missing == [], f"design documents name tests that do not exist: {missing}"


def test_every_entry_states_a_status_from_the_declared_vocabulary() -> None:
    """`contradicted` has to mean one thing, because it decides whether a red test is news.

    A reader who sees a red `SPEC-*` needs to know if they broke something or whether the file has been
    recording a known gap all along. That is only decidable if the status field cannot be improvised.
    """
    declared = re.search(r"`implemented` · `partial` · `not built` · `contradicted`", _text(SPEC))
    assert declared, "the status vocabulary is no longer declared in 'Reading an entry'"
    off = sorted(sid for sid, body in spec_entries().items() if not STATUS_RE.search(body))
    assert off == [], f"spec entries with no status line, or a status outside the vocabulary: {off}"


def test_every_status_entry_has_the_fields_that_make_it_checkable() -> None:
    """The shape #474 fixed into the status file: the rule it grades, the status, where it lives, what proves it.

    A status with no `Today` line is an opinion; a `Today` line with no `Proves it` line is an anecdote.
    Entries whose status is `decision pending` are exempt, because their half is still being decided.
    """
    thin = []
    for spec_id, body in sorted(spec_entries().items()):
        if "decision pending" in body:
            continue
        missing = [f for f in FIELDS if f not in body]
        if missing:
            thin.append(f"{spec_id} missing {missing}")
    assert thin == [], f"status entries missing the fields that make them checkable: {thin}"


def test_every_principle_is_short_and_names_the_case_it_settles() -> None:
    """The point of the split: a rule must be quotable, and it must say which argument it ends.

    Long entries drift back into status prose, which is the file that already holds them; an entry with no
    `Decides:` clause is a principle that cannot be applied to the case that motivated it.
    """
    thin = []
    for spec_id, body in sorted(principle_entries().items()):
        lines = [line for line in body.split("\n") if line.strip()][1:]  # drop the heading
        if "**Decides:**" not in body:
            thin.append(f"{spec_id} has no Decides clause")
        elif len(lines) > PRINCIPLE_MAX_LINES or len(body) > PRINCIPLE_MAX_CHARS:
            thin.append(f"{spec_id} runs to {len(lines)} lines / {len(body)} chars")
    assert thin == [], f"principles too long to quote, or silent about what they decide: {thin}"


def test_routing_policies_are_named_by_the_ids_a_test_can_cite() -> None:
    """`docs/routing.md` §11 is 23 decisions, and #474's finding was that 17 of them had no name at all.

    An unnamed decision cannot be cited from a red test, a guard verdict or a ticket, which is how a rule
    gets reversed by accident: the change is reviewed as code because nothing pointed at it as a decision.
    So every policy bullet there now carries a `SPEC-*` id, the id has to exist in the rules file, and a new
    policy rule that arrives without one fails here instead of quietly joining the unnamed half.

    Three bullets are exempt because they shape what the router *records* rather than what it dispatches, so
    there is no queue behaviour to prove — the principles file catalogues them the same way, under "Also
    binding". An id implies a proof, and inventing one for a rule with no proof would make the id mean less.
    """
    routing = _text(ROUTING)
    section = routing.split(SECTION_11)[1].split("## 12.")[0]
    bullets = [b for b in re.split(r"\n(?=\* )", section.strip()) if b.startswith("* ")]
    assert len(bullets) >= 20, f"docs/routing.md §11 shrank to {len(bullets)} bullets: the policy list moved"

    unnamed = [b.split("\n")[0].strip() for b in bullets if not ID_RE.search(b)]
    assert sorted(unnamed) == sorted(IDLESS_POLICIES), (
        f"§11 policies without an id, or ids claimed for rules that are not policy: "
        f"{[u[:70] for u in unnamed]}"
    )

    cited = set(ID_RE.findall(section))
    unknown = sorted(cited - set(principle_entries()))
    assert unknown == [], f"docs/routing.md §11 cites ids the principles file does not state: {unknown}"

    # The reverse direction is deliberately not asserted: several ruled principles (SPEC-P1's ladder,
    # SPEC-R1's fleet bound, much of `SPEC-F` and `SPEC-H`) are rulings the code does not implement, so
    # they have no current-state policy line to sit on. Their place is the rules file, and `routing.md`
    # §12 is where an approval with no behaviour is catalogued. (`SPEC-S1` sat in that list until #490
    # built it on 2026-11-26, which is when it joined §11 — a ruled decision is a policy line once the
    # code actually enacts it.)


# --------------------------------------------------------------------------- non-vacuity (#291)
def test_the_guards_fail_on_a_split_that_drifted() -> None:
    """One edit each, three reports: an id dropped from the rules, a status made up, a witness invented.

    An id guard that passes on a document missing its entries is the failure #291 was written against — and
    this file's whole value is noticing that four artefacts stopped agreeing.
    """
    # 1. an entry renamed out of the rules file, while the status file and a test still carry the id
    principles = _text(PRINCIPLES)
    dropped_id = next(iter(principle_entries()))
    dropped = principles.replace(f"## {dropped_id}", "## An entry that is not an id any more", 1)
    assert dropped != principles, "the probe could not edit the entry heading"
    assert dropped_id not in principle_entries(dropped), "the entry is still listed after its heading was moved"
    assert dropped_id in set(spec_entries()), f"{dropped_id} is not graded in the status file, so it proves nothing"
    assert [dropped_id] == sorted(set(spec_entries()) - set(principle_entries(dropped))), (
        "the id guard missed the dropped rule"
    )

    # 2. an invented status in the status file, probed against whichever status line is actually first.
    # Pinning this to a particular word would have broken it on #490, which turned the file's only
    # `not built` into `implemented`: a probe whose sample string disappears stops probing and still
    # reports green, which is the vacuity #291 was written against.
    spec_text = _text(SPEC)
    first_status = STATUS_RE.search(spec_text)
    assert first_status is not None, "no declared status line in docs/routing-spec.md: nothing to probe"
    # Which entry that line belongs to, by heading offset — the wording repeats across entries, so
    # matching on the string would name the wrong one.
    victim_head = max((h.start() for h in HEADING_RE.finditer(spec_text) if h.start() < first_status.start()))
    victim = ENTRY_RE.match(spec_text[victim_head:]).group(1)
    made_up = (spec_text[:first_status.start()] + "**Status:** mostly there.**"
               + spec_text[first_status.end():])
    assert made_up != spec_text, "the probe could not edit a status line"
    assert sorted(sid for sid, body in spec_entries(made_up).items() if not STATUS_RE.search(body)) == [
        victim
    ], "the status guard missed the invented status"

    # 3. a witness test renamed where the document still cites the old name
    named = NAMED_TEST_RE.findall(_text(SPEC))
    assert named, "no named test in docs/routing-spec.md: the witness guard would be vacuous"
    name, test = named[0]
    source = _text(REPO / "tests" / name)
    assert re.search(r"^(?:async )?def " + test + r"\b", source, re.MULTILINE)
    assert f"{name}::{test}" in f"{name}::{test}", "the probe could not build the citation"
    broken = source.replace(f"def {test}(", f"def {test}_renamed(", 1)
    assert broken != source, "the probe could not edit the test name"
    assert re.search(r"^(?:async )?def " + test + r"\b", broken, re.MULTILINE) is None, (
        "the probe renamed the test but the guard would still find it"
    )

    # 4. a policy id erased from `docs/routing.md` §11, leaving the decision unnamed again
    routing = _text(ROUTING)
    lost = ID_RE.search(routing.split(SECTION_11)[1].split("## 12.")[0])
    assert lost, "no id in §11 to remove: the naming guard would be vacuous"
    stripped = routing.replace(f"**{lost.group(0)}.**", "", 1)
    if stripped == routing:
        stripped = routing.replace(lost.group(0), "", 1)
    assert stripped != routing, "the probe could not remove the id from §11"
    section = stripped.split(SECTION_11)[1].split("## 12.")[0]
    bullets = [b for b in re.split(r"\n(?=\* )", section.strip()) if b.startswith("* ")]
    unnamed = [b.split("\n")[0].strip() for b in bullets if not ID_RE.search(b)]
    assert len(unnamed) == len(IDLESS_POLICIES) + 1, (
        f"removing {lost.group(0)} from §11 left {len(unnamed)} unnamed policies, not one more than the "
        "declared exempt set"
    )
