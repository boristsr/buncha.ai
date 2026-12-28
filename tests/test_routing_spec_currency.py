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
# `docs/routing.md` §11, the current-state policy list. Its id-less bullets are the rules #474 lists as
# binding but uncitable, because they shape what the router records and stores, not what it dispatches.
SECTION_11 = "## 11. Rules that are policy, not tuning"
IDLESS_POLICIES = (
    "* The engine-address guard is a **standing check on the health cadence**, not a save-time-only one",
    "* A router-authored row is excluded from traffic aggregates and shown as the router's work (#334).",
    # #523's ruling of 2026-11-29: what may become a model row is storage and admission, not dispatch, so
    # like the two above it is guarded by its own implementation tests (`tests/test_audio_engines.py`)
    # and catalogued in the principles file under "Also binding".
    "* A model row is either the engine's own claim or the router's, and says which (#523, ruled by the",
    # #712's ruling of 2026-12-13: what a virtual model may not do to a private key is a rule about
    # which machines a caller may ever reach, so it has no queue behaviour to prove either. Its proof
    # is `tests/test_private_key_virtual_model.py`.
    "* A virtual model does not widen a key's privacy envelope (#712, ruled by the maintainer",
    # #1186's ruling of 2026-12-28: whether a bare model id may resolve to a federated peer's machines is
    # a rule about which machines a caller may ever reach, like #712's above, so there is no queue
    # behaviour to prove. Its proof is `tests/test_peering_catalog.py` — a bare id is served only from the
    # local box with `peer_unnamed` on the refusal note, and the full `<handle>/…` id resolves to the peer.
    "* A peer's federated models are reachable only under their full `<handle>/` id (#1186, ruled by the",
    # #690's ruling of 2026-12-13: exempting the stateless single-shot endpoints from conversation
    # residency is a rule about which requests the mechanism is ever asked of, not about how a queue
    # orders them, so it has no queue behaviour to prove. Its proof is
    # `tests/test_residency_stateless_endpoints.py`, and the principles file catalogues it the same way.
    "* Conversation residency does not reach the stateless single-shot endpoints (#690, extended to",
    # #630's ruling of 2026-12-13: what may leave admission answering from a cached read-set is a rule about
    # when an answer is allowed at all, not about how a queue orders candidates, so there is no queue
    # behaviour to prove. Its proof is `tests/test_admission_cache_invalidation.py` (every write in the
    # ruling's list, and the two windows a concurrent write leaves) with
    # `tests/test_admission_cache_agreement.py` on the other half — a cached answer must equal a fresh one.
    "* **Admission's cached read-set is invalidated by writes and never by a clock (#630, ruled by the",
    # #629's ruling of 2026-12-13: what the conversation registry may forget is a rule about which
    # identities exist at all, not about how a queue orders candidates, so there is no queue behaviour to
    # prove. Its proof is `tests/test_conversation_eviction_holds.py` — the spare under the idle window and
    # the ceiling, the resume that keeps #165 §2's rule intact, and the planner's own answer to "what is
    # claimed" — with the digest line guarded in `tests/test_routing_digest.py`.
    "* **A conversation under a live residency claim is not evictable, and a taken identity may be resumed",
    # #542's ruling of 2026-12-13: the sequence for widening the candidate-side reads — SQLite first by
    # configuration, then event-driven caching for what remains — and the ruled must-stay-live list are
    # rules about when an answer may come from a copy at all, like #630's above, so there is no queue
    # behaviour to prove. The landed half's proof is `tests/test_db_pool.py` (every PRAGMA reported by a
    # live pooled connection, with the page-cache unit dialect pinned).
    "* **The candidate-side reads: SQLite is widened first, and the caching that remains stays",
    # #434's rulings of 2026-12-13 (23210 put the lever on the server, 23215 settled the default's scope):
    # who may switch a machine's stream-to-upstream on, and what a family must have measured before it is
    # on by default, are rules about when a request may go upstream differently — not about how a queue
    # orders candidates, so there is no queue behaviour to prove. Its proof is
    # `tests/test_stream_to_upstream_flag.py` (the three-state resolution, the authority direction, and the
    # two guards that keep a family off until a probe earns it) with
    # `tests/test_stream_upstream_proxy.py` on the exchange itself.
    "* **A machine's stream-to-upstream lever is its owner's, and no engine family has it on (#434, ruled by",
    # #573's ruling of 2026-12-13 (23319): whether the router estimates a request's fit against a machine's
    # window is a rule about what the candidate walk is ever allowed to read, not about how a queue orders
    # the machines it already has, so there is no queue behaviour to prove. Its proof is
    # `tests/test_design_context_fit.py` — a box whose advertised window is smaller than the prompt is still
    # the box that is asked, and still the box that is asked when a wider machine sits beside it — with
    # `tests/test_api_surface.py::test_upstream_rejection_is_forwarded_without_pin_or_verdict` on the other
    # half of the ruling: the engine's own size refusal reaches the caller in the engine's own words.
    "* **The router never asks whether a request fits the machine it is about to send it to (#573, ruled by",
    # #504's ruling of 2026-12-13 (23312): whether the router judges a thinking level is a rule about what
    # the router may weigh at all before it forwards a request, not about how a queue orders machines, so
    # there is no queue behaviour to prove. Its proof is `tests/test_reasoning_effort_authority.py` — a
    # pinned level the engine refuses still arrives at that engine, a caller asking for an undeclared one
    # is answered by the engine rather than the router, and #502's declared level list changes nothing about
    # the body that leaves — with
    # `tests/test_client_config.py::test_a_model_this_router_would_refuse_for_thinking_offers_no_menu` on
    # the half the ruling leaves alone: the `reasoning` capability is still a door the router answers.
    "* **A thinking level is the engine's to accept or refuse, never the router's to judge (#504, ruled by the",
    # #980's ruling of 2026-12-23: the router exposes no mid-stream reasoning-control door because that
    # call addresses one in-flight attempt on one machine, while the queue is fleet-wide (#393), a
    # conversation can be displaced (#513), and a stream can be reassembled elsewhere (#434). It is a
    # non-surface by decision, not a missing feature, so it has no queue behaviour to prove.
    "* **A mid-stream reasoning-control door is a deliberate non-surface (#980, ruled by the maintainer",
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


# Prose names a run of ids as `SPEC-H1`-`H4`: the facet letter is carried from the id on the left, so a
# range is a set of ids, not one id. Counting the literal `SPEC-*` matches instead would report a
# document that names fifteen checks as naming two.
RANGE_RE = re.compile(r"SPEC-([A-Z])\d+`?\s*(?:\u2013|-)\s*`?(?:SPEC-)?(?:[A-Z])?(\d+)")
# The corpus index: one bullet per rig file, naming the ids that file's tests carry.
CORPUS_INDEX_RE = re.compile(r"^- `(tests/test_design_\w+\.py)` \u2014 (.+)$", re.MULTILINE)
# The coverage paragraph, which claims three counts and names the id sets behind them.
COVERAGE_RE = re.compile(
    r"\*\*Coverage of the (\w+) rules\.\*\*\s*(\w[\w-]*) ids have a design-corpus test\s*\((.*?)\)\s*;\s*"
    r"(\w[\w-]*) are read by a live guard check\b.*?declares with `spec=`, which is\s*(.*?)\s*\u2014 and\s*"
    r"(\w[\w-]*)\s+have both",
    re.DOTALL,
)
CARDINALS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
             "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
             "nineteen": 19, "twenty": 20, "twenty-one": 21, "twenty-two": 22, "twenty-three": 23,
             "twenty-four": 24, "twenty-five": 25, "twenty-six": 26, "twenty-seven": 27,
             "twenty-eight": 28, "twenty-nine": 29, "thirty": 30, "thirty-one": 31}


def _ids_named(text: str) -> set[str]:
    """Every id a piece of prose names, ranges included."""
    ids: set[str] = set()
    for letter, last in RANGE_RE.findall(text):
        if letter in FACETS:
            ids |= {f"SPEC-{letter}{n}" for n in range(1, int(last) + 1)}
    return ids | set(ID_RE.findall(text))


def guard_declared_ids(src: str | None = None) -> set[str]:
    """The ids `scripts/queue_guard.py` actually builds a check for."""
    return set(re.findall(r'spec="(SPEC-[' + FACETS + r']\d+)"', _text(GUARD) if src is None else src))


def guard_table_ids(src: str | None = None) -> set[str]:
    """The ids the guard's own docstring table lists, one per ruled behaviour."""
    return set(re.findall(r"^  (SPEC-[" + FACETS + r"]\d+)  ", _text(GUARD) if src is None else src,
                          re.MULTILINE))


def corpus_index(doc: str | None = None) -> dict[str, set[str]]:
    """The spec's rig index: rig file -> the ids its bullet claims for it."""
    return {name: _ids_named(tail) for name, tail in CORPUS_INDEX_RE.findall(_text(SPEC) if doc is None else doc)}


def coverage_drift(doc: str | None = None, guard_src: str | None = None) -> list[str]:
    """Every way the documents' counts disagree with the rigs and checks that exist (#597)."""
    doc = _text(SPEC) if doc is None else doc
    guard_src = _text(GUARD) if guard_src is None else guard_src
    out: list[str] = []

    declared, table = guard_declared_ids(guard_src), guard_table_ids(guard_src)
    if table != declared:
        out.append(f"the guard's docstring table and its `spec=` checks disagree: "
                   f"table-only {sorted(table - declared)}, check-only {sorted(declared - table)}")

    index = corpus_index(doc)
    on_disk = {f"tests/{p.name}" for p in CORPUS}
    out += [f"{name} is in the corpus index but no such file exists" for name in index if name not in on_disk]
    out += [f"{name} exists but the corpus index does not list it" for name in sorted(on_disk - set(index))]

    match = COVERAGE_RE.search(doc)
    if match is None:
        return [*out, "the coverage paragraph no longer states its three counts and the id sets behind them"]
    total, corpus_word, corpus_claim, guard_word, guard_claim, both_word = match.groups()
    claimed_corpus, claimed_guard = _ids_named(corpus_claim), _ids_named(guard_claim)
    indexed = set().union(*index.values()) if index else set()

    for label, word, want in (("rules", total, len(principle_entries())),
                              ("corpus-proven", corpus_word, len(claimed_corpus)),
                              ("guard-read", guard_word, len(declared)),
                              ("both", both_word, len(claimed_corpus & declared))):
        got = int(word) if word.isdigit() else CARDINALS.get(word.lower())
        if got is None:
            out.append(f"coverage paragraph counts {label} as {word!r}, which is not a cardinal this test reads")
        elif got != want:
            out.append(f"coverage paragraph says {word} {label}, and it is {want}")
    if claimed_corpus != indexed:
        out.append(f"the corpus list and the corpus index name different rigs: "
                   f"list-only {sorted(claimed_corpus - indexed)}, index-only {sorted(indexed - claimed_corpus)}")
    if claimed_guard != declared:
        out.append(f"the guard list in the coverage paragraph and the guard's own checks differ: "
                   f"list-only {sorted(claimed_guard - declared)}, check-only {sorted(declared - claimed_guard)}")
    return out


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
    """`docs/routing.md` §11 is 25 decisions, and #474's finding was that 17 of them had no name at all.

    An unnamed decision cannot be cited from a red test, a guard verdict or a ticket, which is how a rule
    gets reversed by accident: the change is reviewed as code because nothing pointed at it as a decision.
    So every policy bullet there now carries a `SPEC-*` id, the id has to exist in the rules file, and a new
    policy rule that arrives without one fails here instead of quietly joining the unnamed half.

    Ten bullets are exempt because they rule on which machines and which requests a mechanism is ever
    reached by, rather than on the order a queue hands out slots, so there is no queue behaviour to prove —
    the principles file catalogues them the same way, under "Also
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


# --------------------------------------------------------------------------- the counts (#597)
def test_the_documents_count_the_rigs_and_checks_that_exist() -> None:
    """The guard reads fifteen checks; its docstring table said fourteen, and the spec said thirteen.

    A reader who counts checks in `docs/routing-spec.md` decides which rules have a live number and goes
    looking, or does not. When the counts are prose the documents drift from the code silently — `SPEC-H4`'s
    check landed in #541 and `SPEC-F4`'s in #513, and neither reached the two places that enumerate them,
    which is also why `SPEC-Q2`'s rig (#522) left the coverage paragraph claiming it had none. The shared-id
    contract (#467, #474, #469) is only worth anything if the count of proofs behind an id is derivable from
    the proofs themselves, so the three counts the coverage paragraph makes, the guard's own table, and the
    rig index are all checked against what is on disk. Same job `tests/test_docs_currency.py` does for
    routes and settings.
    """
    drift = coverage_drift()
    assert drift == [], f"the design documents' proof counts drifted from the code: {drift}"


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
    victim_head = max(h.start() for h in HEADING_RE.finditer(spec_text) if h.start() < first_status.start())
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

    # 5. a check the guard builds, removed from its own docstring table: the drift #597 was filed for.
    # `SPEC-H4`'s check landed in #541 and `SPEC-F4`'s in #513, and neither reached the table or the spec's
    # enumeration, so three documents counted proofs that existed as proofs that did not.
    assert coverage_drift() == [], "the coverage guard is not green today, so this probe proves nothing"
    victim_check = next(iter(sorted(guard_declared_ids())))
    facet_tail = victim_check.split("-", 1)[1]
    assert f"  {victim_check}  " in _text(GUARD), f"the guard's table does not list {victim_check} on its own line"
    assert f"`SPEC-{facet_tail}`" in _text(SPEC), f"the coverage paragraph does not name {victim_check}"
    dropped_table = _text(GUARD).replace(f"  {victim_check}  ", "  (an id the table forgot)  ", 1)
    assert dropped_table != _text(GUARD), "the probe could not remove an id from the guard's table"
    assert coverage_drift(guard_src=dropped_table), f"the guard missed {victim_check} leaving its own table"
    dropped_list_doc = _text(SPEC)
    cov = COVERAGE_RE.search(dropped_list_doc)
    assert cov, "no coverage paragraph to probe"
    enum = cov.group(5)
    assert f"`SPEC-{facet_tail}`" in enum, f"the coverage paragraph's guard list does not name {victim_check}"
    broken_enum = enum.replace(f"`SPEC-{facet_tail}`", "", 1)
    assert broken_enum != enum, "the probe could not remove the id from the guard list"
    dropped_list = dropped_list_doc[:cov.start(5)] + broken_enum + dropped_list_doc[cov.end(5):]
    assert coverage_drift(doc=dropped_list), f"the guard missed {victim_check} leaving the coverage paragraph"
