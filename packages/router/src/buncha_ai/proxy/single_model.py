"""One-shot inference of ``Server.single_model_mode`` from engine evidence (#255).

The flag (#98) serialises a server's concurrent slots to one model at a time, because engines
that keep one model resident unload the previous model when a second starts. Until #255 it was
always a human tick, default off — even when the router had already detected the engine family
and could read the engine's own residency state. The maintainer's rule (ticket comments 6766 and
7680) is deliberately narrow:

* inference runs on **fingerprint cycles only** — the first successful one, and a forced refresh —
  never on ordinary health cycles, so there is no mid-life write to guard and no N-observation
  gate;
* it only ever turns the flag **on**. A wrong *on* silently serialises traffic and nothing absorbs
  it, while a wrong *off* pays the swap window, which #103's warm guard partly absorbs; automating
  the off direction would risk the throughput of a box a human configured on purpose;
* a **human value wins forever**: every surface where naming the value is a decision stamps
  ``single_model_human_set_at``, and this module refuses to run while that marker is set.

The evidence available at that moment, per engine family (6766's table, as narrowed by 7680):

* **LM Studio** publishes a per-model ``state`` on ``/api/v0/models``. Two models resident at
  once is decisive *against* the flag; exactly one resident while several are advertised is the
  verdict 7680 named as the example — its worker keeps one model resident by default, so a
  request for another model must swap it out.
* **Ollama** publishes ``/api/ps``, but holding one model resident says nothing: Ollama keeps
  several resident when memory allows, so one loaded is not exclusivity and the flag stays off.
  Several loaded is decisive against.
* **llama.cpp** keeps one model resident by default, but publishes no load state, and a family
  default is a *prior*, never a verdict by itself — llama.cpp can be launched with several models.
  No direct observation exists at registration, so the flag stays off and the evidence says exactly
  that.
* **oMLX** belongs with Ollama, and did not until #440. It sat in the bullet above on a claim
  attributed to ``engine_state.py``, which that module does not make: what it says about oMLX there
  is only that oMLX publishes no native load state, so the router asks it nothing — a statement
  about the router's wire cost, with nothing either way about residency. The direction comes from
  the hosts. The maintainer reported 2026-11-23 that oMLX holds two or more models resident on these
  hosts, and the ledger says the same thing measured per change: over the 24 h to 2026-12-09 11:07Z
  this fleet's oMLX box (``box-anon``) served **332 turns on a model other than the one it had just
  served**, with the warm gate costing **p50 0.00 s** on them, and **323 of those 332 reported their
  own prefix cached** (median 20,571 tokens) — the model served a moment earlier did not evict the
  one being served now. Its LM Studio box (``box-anon``, `single_model_mode` on) paid **p50 16.15 s**
  for 17 such changes in the same window. A machine that unloads the previous model on a model change
  cannot produce those numbers; one that keeps several up produces exactly them. One resident model
  is therefore not exclusivity, and the flag stays off. Not cosmetic: ``single_model_evidence`` is
  shown on the server card (#255), so the old sentence told an oMLX operator their box was presumed
  to swap models when it does not.
* **vLLM** serves one model per instance, where the flag is moot — and a server advertising one
  model is excluded before any family logic runs, so the absence of a verdict is never read as a
  failed inference.
* **Parakeet** (#523) answers residency on ``/health`` and has no exclusivity ruling, so it reaches
  the branch that reports what the read said — ``N resident of M advertised`` — rather than the one
  that says the family publishes no load state, which would be false of it.

A verdict is always recorded — the flag, the timestamp and a plain sentence naming the evidence —
because an inferred behaviour nobody can see is indistinguishable from a bug (#255 review).
"""
from __future__ import annotations

from dataclasses import dataclass

from ..models import EngineType
from .engines import LOADED, LOADING

# Families whose residency is *exclusive* by default, and which also publish native load state —
# the only shape where one read can positively prove exclusivity (LM Studio). Derived here rather
# than sprinkled across conditions so the reason each family is in or out is one list.
_EXCLUSIVE_BY_DEFAULT: frozenset[str] = frozenset({EngineType.lmstudio.value})
# Families that hold several models up at once: one resident model proves nothing about swaps, so
# they can never support an ON verdict. The phrase is per-family because the evidence is — the
# sentence lands on the operator's server card, and a reason copied from a different engine is a
# reason the card does not actually have.
_MULTI_RESIDENT: dict[str, str] = {
    # 6766's ruling, from what `/api/ps` can and cannot show.
    EngineType.ollama.value: "keeps several models resident when memory allows",
    # #440. This family was in `_PRIOR_ONLY` — "keeps one model resident by default", attributed to
    # `engine_state.py`, which does not make that claim. See the docstring bullet for what the
    # hosts themselves say.
    EngineType.omlx.value: "keeps more than one model resident at a time",
}
# Families known to keep one model resident by default, but which publish no load state: a prior
# without an observation cannot flip anything, because the same family can be launched the other way
# (llama.cpp with several models up is a normal way to run it).
_PRIOR_ONLY: frozenset[str] = frozenset({EngineType.llama_cpp.value})


@dataclass(frozen=True)
class Verdict:
    """What one fingerprint cycle concluded about ``single_model_mode``.

    ``turn_on`` is the only write inference can ever make, and only when the flag is not already
    on; ``evidence`` is the sentence the server card shows and the audit row carries.
    """

    turn_on: bool
    evidence: str


def single_model_verdict(
    engine_type: str | None,
    advertised_count: int,
    load_states: dict[str, str] | None,
) -> Verdict:
    """Decide ``single_model_mode`` from what this fingerprint cycle observed.

    Pure: no session, no writes, nothing async — discovery supplies the detected family, the size
    of the advertised set, and the native load-state read it already took, and this says what
    those facts support. ``load_states`` is None when the family publishes none (or the read
    could not answer), which is a stated absence rather than silence.
    """
    if advertised_count < 2:
        return Verdict(
            False,
            f"the engine advertises {advertised_count} model — single-model mode is a no-op "
            "on a one-model box, so it stays off (#255)",
        )
    family = engine_type or "unknown"
    loaded = sum(1 for state in (load_states or {}).values() if state == LOADED)
    loading = sum(1 for state in (load_states or {}).values() if state == LOADING)

    if family in _EXCLUSIVE_BY_DEFAULT:
        if load_states is None:
            return Verdict(
                False,
                "LM Studio's native load-state read could not answer this cycle, so residency "
                "was not observed and the flag stays off (#255)",
            )
        if loaded >= 2:
            return Verdict(
                False,
                f"LM Studio reports {loaded} models resident at once — this engine does not "
                "serialize residency, so single-model mode stays off (#255)",
            )
        if loaded == 1:
            return Verdict(
                True,
                f"LM Studio reports one model resident while {advertised_count} are advertised "
                "— a request for another model must swap it out, so single-model mode is on "
                "(#255)",
            )
        return Verdict(
            False,
            f"LM Studio reported no settled resident model at registration "
            f"({loaded} loaded, {loading} loading) — residency cannot be read from that, so "
            "the flag stays off (#255)",
        )

    if family in _MULTI_RESIDENT:
        if load_states is not None and loaded >= 2:
            return Verdict(
                False,
                f"{family} lists {loaded} models resident — it holds several at once, so this box "
                "does not serialize residency and the flag stays off (#255)",
            )
        return Verdict(
            False,
            f"{family} {_MULTI_RESIDENT[family]}, so one resident model proves nothing about "
            "swaps; the flag stays off until you set it (#255)",
        )

    if family in _PRIOR_ONLY:
        return Verdict(
            False,
            f"{family} keeps one model resident by default, but it publishes no load state and "
            "a family default is a prior rather than an observation — inference leaves the flag "
            "off, and setting it by hand is the way to turn it on (#255)",
        )

    if load_states is not None:
        # The family answered the residency question and the router still has no ruling about it
        # (#523's audio families are the first to reach here). One resident model among several
        # advertised is only a verdict *for* the flag where the family is known to unload what it
        # held, which is the exclusivity ruling LM Studio carries; anywhere else an ON verdict would
        # serialize traffic on an assumption. The sentence says what was read rather than claiming the
        # engine publishes nothing — the wording below was written for families that truly
        # publish nothing, and reusing it here would call a read that just happened an absence.
        return Verdict(
            False,
            f"the engine family {family} reports {loaded} resident of {advertised_count} advertised, "
            "and this router has no ruling that the family unloads what it held, so the flag stays "
            "off; setting it by hand is the way to turn it on (#255)",
        )

    return Verdict(
        False,
        f"the engine family {family} publishes no load state and this cycle saw no residency "
        "evidence, so the flag stays off (#255)",
    )
