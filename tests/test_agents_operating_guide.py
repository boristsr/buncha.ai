"""The two operating passages an agent reads in `AGENTS.md` before it acts, pinned as text.

`AGENTS.md` is the file an unattended run is told to read first, so a passage that quietly disappears
is a behaviour change nobody reviewed. Two of its passages are contracts rather than prose taste:

* **the triage subsection (#295)** — an agent alone at night has to tell, from this file, what it may
  schedule without asking and what waits for the maintainer. #295's closing comment promised this
  assertion: the subsection exists, names both of the maintainer-only conditions, and says the
  `decision` label is the one place to read what is waiting.
* **the load-testing section (#109)** — the maintainer's 2026-10-21 scope note on #109 lists what that
  section must carry (probe vs stress vs soak vs batchsoak, the two load profiles, client patience
  against the router's queue timeout, load only fleets you own, kill by pattern not port), so each
  required fact is asserted by name rather than left to a reviewer's memory.

Nothing here checks wording quality; it checks that the operating rules are still in the file.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GUIDE = (REPO / "AGENTS.md").read_text(encoding="utf-8")


def _subsection(heading: str) -> str:
    """The body of one heading, up to the next heading of any level."""
    assert heading in GUIDE, f"AGENTS.md has lost the heading {heading!r}"
    tail = GUIDE.split(heading, 1)[1]
    cut = tail.find("\n## ")
    hash_cut = tail.find("\n### ")
    if hash_cut != -1 and (cut == -1 or hash_cut < cut):
        cut = hash_cut
    return tail[: cut if cut != -1 else len(tail)]


# --------------------------------------------------------------------------- #295's triage rule
def test_the_triage_subsection_exists_and_names_what_waits_for_the_maintainer() -> None:
    """#295: an agent may schedule its own tracking tickets, and the two exceptions must be readable."""
    body = _subsection("### Triage: what may be scheduled without approval (#295)")

    # the permission being granted, so the batch does not stall waiting for an approval nobody owes
    assert "Self-logged tracking tickets need no approval" in body

    # exception 1 — reversing a decision the record already contains
    assert "reverses or relaxes a recorded decision" in body
    # exception 2 — a policy choice with more than one defensible answer
    assert "steering question" in body

    # where a human reads what is waiting on them: the label, not a guess from other labels
    assert "`decision` label" in body


def test_the_triage_rule_does_not_claim_to_change_the_rules_above_it() -> None:
    """#295's scope note: scheduling discipline, not authority — the binding rules stay stated."""
    body = _subsection("### Triage: what may be scheduled without approval (#295)")
    assert "scheduling discipline, not authority" in body
    assert "one-ticket-per-commit" in body
    assert "(#158)" in body  # the log-first rule is named as untouched


# --------------------------------------------------------------------------- #109's load-testing section
def test_the_load_testing_section_names_the_four_modes_and_when_to_use_them() -> None:
    """#109 (comment 3976): mode choice was the gap — the file only used to link the tool's README."""
    body = _subsection("## Load testing a live fleet")
    for mode in ("probe", "stress", "soak", "batchsoak"):
        assert f"`{mode}`" in body, mode


def test_the_load_testing_section_carries_both_recommended_profiles() -> None:
    """A mild soak on a warm fleet, and a queue stress *above* the fleet's capacity."""
    body = _subsection("## Load testing a live fleet")
    assert "--filter" in body and "--duration 3600" in body
    assert "summed `max_concurrent`" in body
    assert "--sticky-min 1 --sticky-max 100" in body  # the medium-churn shape for single-model servers


def test_the_client_patience_rule_is_stated_against_the_router_setting_it_must_exceed() -> None:
    """The measured number must be the router's 504, not a client that hung up mid-queue (#98's lesson)."""
    body = _subsection("## Load testing a live fleet")
    assert "queue_wait_timeout_s" in body
    assert "--timeout" in body
    assert "504 queue_timeout" in body
    assert "--failfast-timeout" in body


def test_the_load_testing_section_keeps_the_ownership_and_kill_rules() -> None:
    """Load goes only on fleets you own (with `secprobe` as the no-load exception), and a run dies by pattern."""
    body = _subsection("## Load testing a live fleet")
    assert "only on fleets you own" in body
    assert "secprobe" in body and "#195" in body
    assert "pkill -f 'scripts.loadtest'" in body
    assert "-sTCP:LISTEN" in body


def test_the_load_testing_section_says_a_run_can_be_repeated_and_quotes_its_seed() -> None:
    """#250: a report is comparable only when the seed it drew is stated, so the guide says so."""
    body = _subsection("## Load testing a live fleet")
    assert "--seed" in body and "#250" in body
    assert "seed: none" in body
