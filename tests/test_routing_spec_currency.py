"""The ids in `docs/routing-spec.md` are load-bearing, so something has to check them (#467).

The point of `SPEC-*` ids is that one thing has three names: an entry in the design contract, a test in
the simulated-fleet corpus (#468), and a check in the live guard (#469). A reader who hits a red
`SPEC-Q1` should be able to find what was ruled and what the fleet is doing about it. That only works if
the three artefacts agree on the ids — and nothing else in the repo reads them. `docs/routing.md` is
pinned by `tests/test_docs_currency.py`; this file does the same job for the design contract, on the one
fact that is derivable from the code: **which ids exist, and whether each entry claims a proof.**

What is *not* guarded is the content of the rulings. A ruling is the maintainer's words, and no test can
tell whether this file quotes them truly; that is a review question, and the file cites the comment each
quotation came from so it can be checked against the source.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "docs" / "routing-spec.md"
CORPUS = sorted((REPO / "tests").glob("test_design_*.py"))
GUARD = REPO / "scripts" / "queue_guard.py"

# The facet letters the file's own "Reading an entry" table defines. An id outside this vocabulary is a
# new facet somebody invented without writing down what it means.
FACETS = "QPMCRSHF"
ID_RE = re.compile(r"SPEC-[" + FACETS + r"]\d+")
ENTRY_RE = re.compile(r"^#{2,3} (SPEC-[" + FACETS + r"]\d+)", re.MULTILINE)
STATUS_RE = re.compile(r"\*\*Status:\*\* (implemented|partial|not built|contradicted|decision pending)")
# The fields every entry must carry. `Today` is what makes the distance between intent and code
# checkable; `Proves it` is what stops an entry becoming an aspiration.
FIELDS = ("**Status:**", "**Today.**", "**Proves it.**")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def spec_entries(text: str | None = None) -> dict[str, str]:
    """Each entry's id mapped to the entry's own text, up to the next entry of the same or higher level."""
    spec = _text(SPEC) if text is None else text
    marks = list(ENTRY_RE.finditer(spec))
    return {
        m.group(1): spec[m.start(): (marks[i + 1].start() if i + 1 < len(marks) else len(spec))]
        for i, m in enumerate(marks)
    }


def proven_ids() -> set[str]:
    """Ids the corpus tests or the live guard actually carry."""
    found: set[str] = set()
    for path in (*CORPUS, GUARD):
        found |= set(ID_RE.findall(_text(path)))
    return found


# --------------------------------------------------------------------------- the guards
def test_the_spec_document_exists_and_declares_its_facets() -> None:
    """#467: the intent contract lives in git, next to the current-state one.

    `docs/routing.md` says what happens; #309 says why. Without a third file saying what was *asked
    for*, "the suite is green" is the only available answer to "is the queue correct" — and #467's body
    records why that answer is not one.
    """
    assert SPEC.exists(), "docs/routing-spec.md is gone: the design intent has nowhere to live"
    spec = _text(SPEC)
    assert "routing.md" in spec and "#309" in spec, (
        "the file must say how it relates to the current-state document and the decision log, or the "
        "three become competing sources of truth"
    )
    assert re.search(r"^### Facets", spec, re.MULTILINE), (
        "the facet letters are what make an id readable (`C` is conversation, `M` is model); without "
        "the table, `SPEC-C1` and `SPEC-M1` are noise"
    )
    assert "not a second current-state document" in spec.lower(), (
        "the file must disclaim precedence over docs/routing.md, because its `Today` lines describe "
        "code they do not track"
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


def test_every_entry_claims_a_proof_or_says_why_it_has_none() -> None:
    """An entry is a testable claim, or it says which ticket is holding it instead.

    Two shapes are acceptable. A ruled entry names the simulated test and the live check. A residency
    entry that no corpus test can reach yet names the ticket that measures it — #446, #465, #466 are
    measurements, not implementations, and an entry pretending otherwise would invent a proof.
    """
    unproven = []
    for spec_id, body in sorted(spec_entries().items()):
        has_test = re.search(r"tests/test_design_\w+\.py::test_\w+", body) is not None
        has_guard = "queue_guard" in body
        if has_test or has_guard:
            continue
        # The residency entries are the ones with no proof yet: they are open measurements, not
        # implemented rules, and the honest statement of that is a ticket plus a status that says so.
        cites_ticket = re.search(r"#\d{3}", body) is not None
        admits_open = "decision pending" in body or "by measurement" in body
        if not (cites_ticket and admits_open):
            unproven.append(spec_id)
    assert unproven == [], (
        f"spec entries with neither a named proof nor a ticket and an open status: {unproven}"
    )


def test_every_entry_states_a_status_from_the_declared_vocabulary() -> None:
    """`contradicted` has to mean one thing, because it decides whether a red test is news.

    A reader who sees a red `SPEC-*` needs to know if they broke something or whether the file has been
    recording a known gap all along. That is only decidable if the status field cannot be improvised.
    """
    declared = re.search(r"`implemented` · `partial` · `not built` · `contradicted`", _text(SPEC))
    assert declared, "the status vocabulary is no longer declared in 'Reading an entry'"
    off = sorted(sid for sid, body in spec_entries().items() if not STATUS_RE.search(body))
    assert off == [], f"spec entries with no status line, or a status outside the vocabulary: {off}"


def test_the_entry_fields_are_present_where_a_ruling_is_quoted() -> None:
    """The shape that makes an entry checkable: the ruling, where it is today, and what proves it.

    A quote with no `Today` line is a wish; a `Today` line with no `Proves it` line is an anecdote.
    Entries whose status is `decision pending` are exempt, because their half is still being decided.
    """
    thin = []
    for spec_id, body in sorted(spec_entries().items()):
        if "decision pending" in body:
            continue
        if re.search(r"^> ", body, re.MULTILINE):
            missing = [f for f in FIELDS if f not in body]
            if missing:
                thin.append(f"{spec_id} missing {missing}")
    assert thin == [], f"quoted rulings without the fields that make them testable: {thin}"


# --------------------------------------------------------------------------- non-vacuity (#291)
def test_the_id_guards_fail_on_a_doc_that_dropped_an_entry_and_a_status() -> None:
    """One edit, two reports: an entry deleted, and a status made up.

    An id guard that passes on a document missing its entries is the failure #291 was written against —
    and this guard's whole value is noticing that three artefacts stopped agreeing.
    """
    spec = _text(SPEC)
    dropped_id = next(iter(spec_entries()))
    dropped = spec.replace(f"## {dropped_id}", "## An entry that is not an id any more", 1)
    assert dropped != spec, "the probe could not edit the entry heading"
    assert dropped_id not in spec_entries(dropped), "the entry is still listed after its heading was moved"
    assert dropped_id in proven_ids(), f"{dropped_id} is not carried by a test or a check, so it proves nothing"
    assert [dropped_id] == sorted(proven_ids() - set(spec_entries(dropped))), (
        "the id guard missed the deleted entry"
    )

    made_up = spec.replace("**Status:** not built.", "**Status:** mostly there.**", 1)
    assert made_up != spec, "the probe could not edit a status line"
    assert sorted(sid for sid, body in spec_entries(made_up).items() if not STATUS_RE.search(body)) == [
        next(sid for sid, body in spec_entries(spec).items() if "**Status:** not built." in body)
    ], "the status guard missed the invented status"
