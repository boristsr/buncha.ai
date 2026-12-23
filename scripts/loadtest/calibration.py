"""Measured per-machine timings for ``sim_engine`` (#411).

``sim_engine`` (#370) answers a routing question on a shape it was written by hand: a fixed latency, a
prefill that scales with prompt size by an authored factor, a swap cost that is a constant. That is the
right shape for *reproducibility* — a constant is a thing a seed reproduces — and the wrong one for a
*tuning* question, because the number that decides the answer is the one we made up. #381's lease ceiling
and #355's chain yield both end at that wall, and the maintainer's rule for both is the same:

    "Ideally our simulated fleet starts taking numbers from a real fleet for prefill speed, generation
    speed and model swap timing."

This module reads those three numbers out of a running router's own ledger, through the same admin API an
operator uses, and writes them to a JSON sidecar `sim_engine` can load. Nothing here runs in the router;
it is a reader, not an instrument, and its whole job is to turn rows that already exist into a fleet a
simulation can copy.

The three quantities, and why each one is read the way it is
------------------------------------------------------------
| Quantity | Read from | Why that predicate |
|---|---|---|
| **Swap / load** | `warm_gate_ms` on served rows where it is **non-zero** | #211's column is the gate's own load window: NULL means no gate ran, 0 means the model was already resident. A median over zeros would report a free swap on a machine that has never loaded anything — so `monitor/analytics.median_warm_gate_ms` (#334) filters the same way, and calibration has to agree with it or the two numbers would price one fact differently. p50 **and** p90: a lease ceiling has to survive the slow load, not the average one. |
| **Generation speed** | `decode_ms` against `completion_tokens` | `decode_ms` is the first-token→last-token window (`monitor/analytics._derived`), which is generation and nothing else. It only exists on a stream that reported usage, so a row without it leaves the rate unmeasured rather than charging the whole request to generation. The completion-token floor is #216's (`SPEED_MIN_TEXT_TOKENS`): a probe reply of one token measures scheduling, not a 26 B model's decode throughput. |
| **Prefill cost** | `prefill_ms` whole — never less `warm_gate_ms` (#928 amendment, comment 30515) — against **uncached** tokens, or against the whole prompt where that engine reports no cached count (#928 E) | The cost a hand-over actually pays is rebuilding what the discarded cache held, so the denominator is the tokens the engine did *not* hit, and the numerator is what is left of the first-token wait once the load that same turn paid is subtracted (#211). #928 D refuses the row outright on a machine whose ledger cannot record a load separately. `prefill_ms` is TTFT; the router measures it separately from queue wait, so a warm row's small number is a real warm number and would understate a cold replay. |
| **Which machines these figures can describe** | `engine_type` and `single_model_mode` on the Server record, not the ledger | Neither is a quantity, and both decide whether the three above are what their names say: the kind says whether weights come into memory where the router is looking (#899), the flag says whether a model load has a column of its own at all (#930). They are read from the Server record because the ledger never writes either. |

A quantity with no rows is **None**, never a zero (#66). The sidecar carries the sample counts beside the
figures so a reader can see the difference between "this box loads in 4.2 s" and "this box has never been
seen loading", and `sim_engine` refuses to quietly fall back: it names the constant it used instead.

Whose numbers these are (#899)
------------------------------
The three quantities above are the costs of **a machine that brings weights into memory**. The ledger holds
rows for machines that are not one: `openai` is the OpenAI-compatible floor, which says the endpoint speaks
OpenAI and nothing about what is behind it (one machine under that kind advertises `kokoro` and
`parakeet-tdt-0.6b-v3`, so its rows are an audio door's, not a text engine's), and `llm_router` is another
buncha.ai instance (#139). Their rows
are honest — `prefill_ms` really was TTFT, `decode_ms` really was the generation window — and reading them
as a box's costs is not a smaller number, it is a different measurement. A 7-day read of the live fleet
(2026-12-16) is the signature: on one relay, `box-anon`, the weight `qwen3.5-4b` reports prefill
**6 855 091 ms/1k** with decode **3 183 ms/token**, and `google/gemma-3-4b` reports prefill
**3 598 667 ms/1k** with decode **0.9 ms/token** — four orders of magnitude apart, in opposite directions,
on one machine.

So the sidecar also records, per machine, the `engine_type` the router itself stored, and both readers say
it out loud: this tool prints which machines are relays and which were never fingerprinted, and
`sim_engine`'s start-up header names the kind beside the machine it took its figures from. Naming is not a
verdict, and #900 ruled it stays that way (option A, comment 29355): a relay's calibration is applied and
flagged, never refused — the oddity is said, and the operator decides.

The other thing that read turned up is that plausibility is not a threshold either: legitimate prefill on
real weight-loading engines spans 42 ms/1k to 17 642 ms/1k on one machine, so any band wide enough to admit
what is real excludes nothing. What the reader prints instead is each machine's measured load windows side
by side, which is how a 9 ms "model load" on a box whose other loads are 5.9 to 34 s gets seen — by the
person about to price a lease off it, with both figures in front of them.

Which machines can have a load figure at all (#930)
---------------------------------------------------
The kind is not the only fact a figure rests on. `warm_gate_ms` — the load window itself — is stamped only
inside `if ch.server.single_model_mode …` (`proxy/router.py:4963`), and when the gate measures a load it
restarts the attempt clock, so the load leaves `ttft_ms` too. Two consequences, both measured on the live
fleet across three consecutive 7-day windows (#910), and neither visible in a sidecar that names only the
kind:

* **A machine without the flag cannot produce a load figure.** Its `NULL` is absence, not cheapness, and it
  is no evidence the box never swaps. In the read 2026-12-14 .. 2026-12-21 (87 046 rows, 15 machines), 12
  machines have no warm gate at all, and the 3 that do — `box-anon` by its operator, `box-anon` and
  `box-anon` by inference — are the only 3 with any load figure.
* **On such a machine a model load has no column of its own**, so it sits in `ttft_ms` → `prefill_ms` and
  the prefill predicate divides it by tokens. The same weight on the same box, one fortnight apart: gate
  on → load 10 598 ms and prefill 179.5 ms/1k; gate off → no load column and prefill 66 921.6 ms/1k. The
  field therefore decides whether the *prefill* figure is a prefill, not only whether the load figure can
  exist — and it is a setting rather than a property of a machine: it flipped between two of those windows,
  and a sidecar with only the kind would have explained nothing about why its numbers moved.

So the sidecar records `single_model_mode` with `single_model_inferred` (#255's provenance: an
on-by-inference flag is an earlier verdict standing, and inference never lowers it), and both readers say
it. For the prefill figure this stopped being only naming on 2026-12-23, when #928 ruled A-now: a machine
whose ledger cannot see a load separately has **no prefill sample**, not a slow one — see the next section.
#900 ruled that it should not be refused (option A, 29355): a relay's whole calibration stays usable, and
the flagging above is the whole response.

What makes a row a prefill sample (#928)
----------------------------------------
The gate decides whether a load figure exists, and #910's reads showed it decides the prefill figure too.
A load leaves no column on a gate-less machine, so it is inside `ttft_ms` when the prefill predicate
divides — which is how `box-anon`'s `gemma-4-E2B-it-MLX-8bit` printed **66 921.6 ms/1k** in the window with
the flag off and **179.5 ms/1k** in the window with it on, on the same weight and the same box. A ~10.6 s
load waited before the first token in both.

The ruling is two rules on the reader (#928 comment 29339, options D and E):

* **D — provenance.** A sample is accepted only from a machine whose fact says `single_model_mode` is on,
  because that is the only shape under which `warm_gate_ms` is stamped at all; an unknown flag is not "on"
  (#66). The numerator is the row's own first-token wait, **never reduced by `warm_gate_ms`**: #211 stamps
  the gate and then restarts the attempt clock (`proxy/router.py:5046`), so a row whose load column is
  non-zero never contained that load in its wait, and subtracting under-reported the rate (the amendment,
  comment 30515: a 500 ms load followed by a 1 000 ms prefill priced as 500). Refused rows are counted on
  the pair, so `prefill=UNMEASURED` can say "this ledger cannot see loads" instead of "the window was short".
* **E — a missing cache count means zero cached.** A machine that reports no cached count at all (#437) has
  no `uncached_tokens` on any row, and #931's answer was to call it unsamplable. The rate is taken over
  `prompt_tokens` instead, the same rule `monitor/analytics._uncached_prompt` already applies to every rate
  the router shows (#486), and the pair says how many rows used that denominator. It is an estimate whose
  error has a fixed direction: a silent cache hit is charged as work, so the figure reads slow.

Measured effect on the live fleet: `box-anon`'s 14 load-bearing rows stop being priced as prefill, and
`box-anon`'s 897 clean rows come back at 38–124 ms/1k. What this does **not** do is the ticket's option F —
give gate-less machines a load window of their own from the router's own knowledge of a model flip. That is
the instrument fix, it is routing-side, and it is the follow-up #928 names.

Which machines can have a prefill rate at all (#931)
-----------------------------------------------------
The gate decides whether a load figure can exist. Independently, the prefill *rate* needs a denominator the
gate has nothing to do with: a duration over tokens, where `prefill_ms` is `ttft_ms` and is stamped whether
or not the engine reported any token counts. So a machine can measure time-to-first-token and never write
the tokens it is a time-to-first-token for, and every `prefill=UNMEASURED` on it is a column that will stay
empty however long the window is. Measured: `box-anon` on 2026-12-19 .. 12-21, 5 142 served rows,
`prefill_ms` valued on a fifth of them, `cached_tokens`/`uncached_tokens` NULL on all of them, warm gate on
and 63 load figures to prove the window was long enough. The reader names those machines after the figures
(`prefill_blind_machines`), keeping them apart from machines whose window simply held no prefill clock, and
apart from a `0` denominator, which is a full cache rather than a missing column.

#928 E narrowed this population. `box-anon` is the machine above, and it is no longer blind: reporting no
cached count now means zero cached for the rate, so its rows are sampled over `prompt_tokens` and said to
be estimates. What is left here is the machine that reports no token count of either kind — a duration with
nothing to divide it by at all — and the estimate machines are named separately, with the direction of their
error, because a reader choosing between the two is choosing between "read somewhere else" and "this rate is
a ceiling".

This census is about rows rather than about a server record, so it is computed at read time and is not in
the sidecar: no schema field, and `sim_engine` never sees it.

Run it against a live router and point `sim_engine` at what it writes::

    python -m scripts.loadtest.calibration --base-url https://router.example \\
        --token-file secure_content/your-admin-token --window 7d --out calibration.json
    python -m scripts.loadtest.sim_engine --fleet fleet.toml   # [[engine]] calibration = "calibration.json"

`--window` can only read the period that ends now, so two runs a week apart are one sample taken twice.
`--from` / `--to` name the period instead (#929) — which is what a second, non-overlapping window needs,
and #910 comment 28040 is why that is worth having: a relay signature at 6 855 091 ms/1k in one fortnight
and one row of the same relay in the next::

    python -m scripts.loadtest.calibration --base-url ... --token-file ... \\
        --from 2026-12-07 --to 2026-12-14 --out calibration-prev.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The route's own ceiling (`limit` is `le=500`), and the shortest time slice worth asking for: below
# this, a slice that still truncates means more than 500 rows landed in it, and the honest answer is
# that this window is too hot to read in one pass. Same discipline as `scripts/queue_guard.py`, which
# halves truncated slices rather than trusting the newest 500 rows as the whole hour.
_API_LIMIT = 500
_API_MIN_SLICE_S = 30

# #216's floor, imported nowhere so this reader and the speed board can drift apart by accident — the
# value is restated here and `tests/test_loadtest_calibration.py` pins that they agree.
_MIN_TEXT_TOKENS = 8

# Engine families that never bring weights into memory, restated from `buncha_ai.models.EngineType`
# (#899) for the same reason as the floor above — a script under `scripts/` does not import the app — and
# pinned against the enum by a test so this list cannot outlive a rename. Both are families the router's
# own wording calls what they are: `openai` is the OpenAI-compatible floor (an OpenAI-shaped door, which
# says nothing about what answers it), and
# `llm_router` is "the endpoint is not an engine at all" (#139). A row from either is a turn's timings,
# not a load window, so a simulation that copies them is pricing a cost that does not exist there.
#
# This list says which kinds are *definitely not* boxes. It is deliberately not "the kinds that are":
# `kokoro` and `parakeet` mount audio doors (#523) and a never-fingerprinted server is None, and both of
# those go no further than being named in the summary. #900 ruled that naming is the whole response
# (option A, 29355): this list feeds the summary sentence, never a refusal.
NON_LOADING_ENGINE_KINDS = frozenset({"openai", "llm_router"})

# Schema 3 adds the warm-gate flag per machine (#930), on top of schema 2's engine kind (#899). Bumped
# rather than made optional, for #899's reason restated: a file without the field does not merely lack a
# column, it answers "could this machine's load figure exist at all, and is its prefill figure a prefill?"
# with silence — and #910's reads are the demonstration that the question is not rhetorical. One machine
# (box-anon) carried seven pairs with load windows from 239 ms to 33 s in one window and none in the window a
# fortnight later, and one weight on it went from 179.5 ms/1k prefill to 66 921.6, because one setting on
# the machine changed between the two and the sidecar had recorded only its kind.
#
# Schema 4 changes what `prefill_ms_per_1k` *means* (#928 ruling A-now): a sample is accepted only from a
# machine whose ledger can see a model load separately. A schema-3 file priced time-to-first-token whole,
# on any machine, so its number is not the same quantity under the same name — exactly the failure this
# version exists to stop. It also records which denominator each pair used, because ruling E divides by the
# whole prompt when the engine reports no cached count, and that estimate reads slow whenever the engine
# cached silently.
#
# Schema 5 removes the numerator subtraction schema 4 added (#928 amendment, comment 30515). #211 stamps
# the gate and then restarts the attempt clock (`proxy/router.py:5046`), so on this router's wire a row
# whose `warm_gate_ms` is non-zero reports a first-token wait that never contained the load; subtracting
# priced a 1 000 ms prefill behind a 500 ms load as 500. A schema-4 file's `prefill_ms_per_1k` is a
# different, smaller quantity under the same name on exactly the rows that paid a load.
CALIBRATION_SCHEMA = 5

# The admin pages take a window as `7d` / `36h` / `45m`; the same vocabulary here keeps a caller
# typing the number they already see on the dashboard.
_WINDOW_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


@dataclass(frozen=True)
class MeasuredModel:
    """What one machine's own traffic says about one model.

    Every figure is None when the window held nothing that measures it. That is the load-bearing detail:
    a zero swap would make a machine whose ledger never recorded a load look like the fastest box in the
    fleet, and a lease ceiling priced off it would hold a model in place for the wrong reason.

    `engine_type` is the router's own fingerprint of the machine these rows came from (#899), copied onto
    every pair on that machine. Denormalised on purpose: the pair is the unit every consumer reads, and a
    machine-level map would let a reader price one model with another machine's kind — which is exactly how
    a relay's turn timings end up as a simulated box's prefill rate. None means the machine was never
    fingerprinted, which is a fact worth printing rather than a box to assume.

    `single_model_mode` and `single_model_inferred` (#930) say whether this machine's warm gate can run at
    all, and who said so. They are on every pair for the same reason the kind is, and they carry the same
    risk if they are missing. `warm_gate_ms` is stamped only under `if ch.server.single_model_mode …`
    (`proxy/router.py:4963`), so on a machine without the flag a load has no column of its own and reaches
    the reader inside `ttft_ms` → `prefill_ms` (#928): the field says both whether the load figure can
    exist and whether the prefill figure is one. `single_model_inferred` is #255's provenance and it is
    load-bearing, because inference never lowers the flag — an on-by-inference flag is a standing verdict
    from an earlier window, not the operator's word. All three are None when the machine was not in the
    servers answer at all: no claim in either direction (#66).
    """

    machine: str
    model: str
    engine_type: str | None = None
    single_model_mode: bool | None = None
    single_model_inferred: bool | None = None
    samples: int = 0
    swap_ms_p50: float | None = None
    swap_ms_p90: float | None = None
    swap_samples: int = 0
    decode_ms_per_token_p50: float | None = None
    decode_ms_per_token_p90: float | None = None
    decode_samples: int = 0
    prefill_ms_per_1k_p50: float | None = None
    prefill_ms_per_1k_p90: float | None = None
    prefill_samples: int = 0
    # #928 ruling E: how many of those samples were divided by the **whole prompt** because the engine on
    # this machine reports no cached count at all (#437's LM Studio shape). The rate is then the best
    # estimate available and not a measured uncached count, and it reads *slow* whenever the engine cached
    # part of the prompt and said nothing — which is why the count rides on the pair rather than being a
    # fact only the header knows.
    prefill_prompt_token_samples: int = 0
    # #928 ruling D: rows on this pair that had a prefill clock and were **refused**, because the machine
    # has no warm gate and therefore no column a model load could be recorded in. Counted so an
    # `UNMEASURED` says "this ledger cannot separate a load from a prefill" instead of "read longer".
    prefill_gateless_rows: int = 0

    def swap_ms(self, percentile: str) -> float | None:
        """The measured load window at the named percentile, or None when nothing measured it.

        `p90` exists because #381's ceiling is a bound a lease has to survive, and the mean load is not
        that bound; `p50` is the default because a simulation whose every cold request paid the 90th
        percentile is a pessimism machine, not a fleet.
        """
        if percentile == "p90":
            return self.swap_ms_p90
        if percentile == "p50":
            return self.swap_ms_p50
        raise ValueError(f"unknown swap percentile {percentile!r} (expected p50 or p90)")

    def report(self) -> str:
        """One line naming every figure this machine measured, or the absence that stands in for it."""
        parts = [f"{self.machine}/{self.model} n={self.samples}"]
        for label, value, count in (
            ("swap", self.swap_ms_p50, self.swap_samples),
            ("decode", self.decode_ms_per_token_p50, self.decode_samples),
        ):
            parts.append(f"{label}={_fmt(value)}ms (n={count})" if value is not None
                         else f"{label}=UNMEASURED")
        parts.append(self.prefill_report())
        return " ".join(parts)

    def prefill_report(self) -> str:
        """The prefill figure with the denominator and the numerator it was actually built from (#928).

        Four states a reader has to be able to tell apart, because the same `ms/1k` means four different
        measurements:

        * a rate on tokens the engine had to compute — the only one that is a prefill rate in name;
        * a rate on the whole prompt, because that engine reports no cached count (ruling E). Honest, and
          it reads slow whenever the engine cached part of the prompt silently;
        * no rate, because every row came from a machine with no warm gate, where a model load has no
          column of its own and sits inside time-to-first-token (ruling D — refused, not priced);
        * no rate because the window held no prefill clock, which is the sampling case and is fixed by a
          longer window.
        """
        if self.prefill_ms_per_1k_p50 is None:
            if self.prefill_gateless_rows:
                return (f"prefill=UNMEASURED ({self.prefill_gateless_rows} row(s) refused: this machine "
                        f"has no warm gate, so its time-to-first-token may be a load wearing a prefill "
                        f"unit — #928 D)")
            return "prefill=UNMEASURED"
        rate = f"prefill={_fmt(self.prefill_ms_per_1k_p50)}ms"
        if self.prefill_prompt_token_samples == self.prefill_samples:
            return (f"{rate} (n={self.prefill_samples}, whole-prompt denominator: this engine reports no "
                    f"cached count, so a silent cache hit reads as work — #928 E)")
        if self.prefill_prompt_token_samples:
            return (f"{rate} (n={self.prefill_samples}, {self.prefill_prompt_token_samples} of them on the "
                    f"whole prompt because no cached count was reported — #928 E)")
        return f"{rate} (n={self.prefill_samples}, uncached tokens)"


@dataclass(frozen=True)
class ServerFact:
    """What a machine's own record says about the two instruments that decide its figures (#930).

    Split out of `MeasuredModel` because it is read once per machine, not once per row, and because a
    machine absent from the servers answer has no fact at all — the two states are "unknown", not "off".
    See `MeasuredModel`'s fields of the same names for what each one settles about the ledger's numbers.
    """

    engine_type: str | None = None
    single_model_mode: bool | None = None
    single_model_inferred: bool | None = None

    def gate(self) -> str:
        """One short phrase: can this machine's warm gate run, and who said so (#255, #930).

        Printed as-is by `sim_engine`'s start-up line, so it stays compact. Three states are named and
        never merged: `None` is not `False` (#66), because "the flag is off" and "this token cannot see the
        server" both leave `warm_gate_ms` empty and mean entirely different things about the machine.
        """
        if self.single_model_mode is None:
            return "warm gate unknown"
        if not self.single_model_mode:
            return "warm gate off"
        return ("warm gate on by inference" if self.single_model_inferred
                else "warm gate on by operator")


def _fmt(value: float | None) -> str:
    return f"{value:.0f}" if value is not None and value >= 10 else (
        f"{value:.1f}" if value is not None else "-")


def percentile(values: list[float], q: float) -> float | None:
    """Exact nearest-rank quantile — the same rule `monitor/analytics._distribution` uses.

    SQLite has no percentile function and the router reads one by OFFSET at
    `round(q * (n - 1))`; a calibrated simulation that interpolated instead would report a number no
    real row ever paid, and the whole point is that its numbers *are* rows.
    """
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def summarise(rows: list[dict[str, Any]], *,
              facts: dict[str, ServerFact] | None = None) -> dict[str, dict[str, MeasuredModel]]:
    """Group raw ledger rows into ``{machine: {model: MeasuredModel}}``.

    Rows are the admin route's own JSON. Router-side estimate rows (`router_work`) are dropped: they
    carry no engine time, so a swap priced from one would be priced from the router's arithmetic. Rows
    that are not a served turn are dropped for the same reason — a refused request paid no load window.

    `facts` is `{server name: ServerFact}`, and it decides what a **prefill sample** is (#928 ruling A-now,
    the ticket's D + E). `warm_gate_ms` is stamped only under `if ch.server.single_model_mode …`
    (`proxy/router.py:5022`, `:5051`), so on a machine without the flag a model load has no column of its
    own and arrives inside `ttft_ms` → `prefill_ms`, and the rate below would divide a 10-second load by a
    prompt's tokens and print it as milliseconds per 1k. Ruling D therefore accepts a sample only from a
    machine whose fact says the gate is **on** — an unknown flag is not "on" (#66) — and takes the "subtract
    the load window where both exist" of the ruling's wording as already paid by the router: #211 restarts
    the attempt clock after stamping the gate (`proxy/router.py:5046`), so a row whose `warm_gate_ms` is
    non-zero reports a first-token wait that never contained the load, and subtracting under-reported the
    rate (#928's amendment, comment 30515: gate 500, prefill 1 000 priced as 500). The numerator is the
    row's own wait, whole. Rows refused are counted on the pair, so an `UNMEASURED` can say the ledger
    cannot see loads rather than the window was short.

    Ruling E is the denominator: a machine that reports no cached count at all (#437) has no
    `uncached_tokens` on any row, and #931's answer was to call it unsamplable. The ruling is that missing
    cache evidence means zero cached — the same rule `monitor/analytics._uncached_prompt` already applies
    to every rate the router shows (#486) — so the sample is taken over `prompt_tokens` and the pair says
    how many rows used that denominator. It is an estimate and it reads slow whenever the engine cached
    part of the prompt without saying so, which is what `prefill_report` prints.
    """
    known = facts or {}
    grouped: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(
        lambda: {"swap": [], "decode": [], "prefill": [], "prefill_prompt": [],
                 "prefill_refused": [], "all": []})
    for row in rows:
        if not _is_served(row):
            continue
        machine, model = row.get("server_name"), row.get("model_resolved")
        if not machine or not model:
            continue
        bucket = grouped[(machine, model)]
        bucket["all"].append(1.0)

        gate = row.get("warm_gate_ms")
        if gate is not None and int(gate) > 0:
            bucket["swap"].append(float(gate))

        decode, ctok = row.get("decode_ms"), row.get("completion_tokens")
        if decode is not None and int(decode) > 0 and ctok is not None and int(ctok) >= _MIN_TEXT_TOKENS:
            bucket["decode"].append(int(decode) / int(ctok))

        prefill = row.get("prefill_ms")
        if prefill is None or int(prefill) <= 0:
            continue
        if (known.get(machine) or ServerFact()).single_model_mode is not True:
            bucket["prefill_refused"].append(1.0)
            continue
        # #211 stamps the gate's window and then **restarts the attempt clock** (`proxy/router.py:5046`), so
        # on a row whose `warm_gate_ms` is non-zero the first-token wait never contained that load, and the
        # ruling's "subtract the gate where both exist" applied anyway would under-report exactly the rows
        # the gate proves (#928 amendment, comment 30515). The numerator is the row's own wait, whole; the
        # shape subtraction was written for — a load hidden inside TTFT — only exists on gate-less
        # machines, whose rows D refuses above.
        net = int(prefill)
        uncached, prompt = row.get("uncached_tokens"), row.get("prompt_tokens")
        if uncached is not None:
            # A `0` here is an answer, not a missing column: the prompt came from cache and the engine
            # computed nothing, so the row measured a cache lookup and prices no prefill (#66).
            if int(uncached) > 0:
                bucket["prefill"].append(net / int(uncached) * 1000.0)
        elif prompt is not None and int(prompt) > 0:
            bucket["prefill"].append(net / int(prompt) * 1000.0)
            bucket["prefill_prompt"].append(1.0)

    out: dict[str, dict[str, MeasuredModel]] = defaultdict(dict)
    for (machine, model), bucket in grouped.items():
        out[machine][model] = MeasuredModel(
            machine=machine, model=model, samples=len(bucket["all"]),
            swap_ms_p50=percentile(bucket["swap"], 0.5),
            swap_ms_p90=percentile(bucket["swap"], 0.9),
            swap_samples=len(bucket["swap"]),
            decode_ms_per_token_p50=percentile(bucket["decode"], 0.5),
            decode_ms_per_token_p90=percentile(bucket["decode"], 0.9),
            decode_samples=len(bucket["decode"]),
            prefill_ms_per_1k_p50=percentile(bucket["prefill"], 0.5),
            prefill_ms_per_1k_p90=percentile(bucket["prefill"], 0.9),
            prefill_samples=len(bucket["prefill"]),
            prefill_prompt_token_samples=len(bucket["prefill_prompt"]),
            prefill_gateless_rows=len(bucket["prefill_refused"]),
        )
    return {machine: dict(models) for machine, models in out.items()}


# --------------------------------------------------------------------------- the sidecar
def save(path: Path, sidecar: dict[str, Any]) -> None:
    path.write_text(json.dumps(sidecar, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load(path: Path) -> dict[str, dict[str, MeasuredModel]]:
    """Read a sidecar back, and refuse one written by an older reader.

    A calibration file whose schema this reader does not know would silently mean *different numbers
    with the same names* — the failure mode #66 is about, and the reason the version is checked rather
    than trusted. Schema 2 specifically carries which kind of engine each machine is (#899), schema 3
    whether its warm gate can run at all (#930), schema 4 which rows were allowed to be a prefill sample
    and over what denominator (#928), and schema 5 that the prefill numerator is the row's own
    first-token wait, never less `warm_gate_ms` (#928's amendment). An older file is not merely missing
    fields: it cannot say whether its figures are a box's costs or a remote API's turn timings, nor
    whether its load column was ever writable, nor whether its `prefill_ms_per_1k` is a prefill at all
    rather than a wait with a load taken off it that never contained one.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    schema = raw.get("schema")
    if schema != CALIBRATION_SCHEMA:
        raise ValueError(
            f"{path}: calibration schema {schema!r}, this reader wants {CALIBRATION_SCHEMA}. Schema "
            f"{CALIBRATION_SCHEMA} records each machine's engine kind (#899), whether its warm gate can "
            f"run at all (#930), under #928 which machine's rows were allowed to be a prefill sample and "
            f"what denominator it was divided by, and under #928's amendment that the numerator is the "
            f"row's own first-token wait, never less `warm_gate_ms` (#211 restarts the attempt clock, so "
            f"the load was never inside it) — the facts that say whether its load window is a box bringing "
            f"weights in, and whether its prefill rate is a prefill rather than a load the router measured "
            f"nowhere else or a subtraction that deleted it. Re-read the ledger: "
            f"`python -m scripts.loadtest.calibration --base-url ... --token-file ... --out {path.name}`."
        )
    machines = raw.get("machines") or {}
    return {
        machine: {model: MeasuredModel(**entry) for model, entry in models.items()}
        for machine, models in machines.items()
    }


def sidecar_doc(rows: list[dict[str, Any]], *, base_url: str, since: datetime, until: datetime,
                facts: dict[str, ServerFact] | None = None) -> dict[str, Any]:
    """The sidecar a `sim_engine` run reads: the fleet's measured figures, and whose they are.

    `facts` is `{server name: ServerFact}` from `read_server_facts`. A machine missing from it is recorded
    with all three fields None — which covers both a server this token cannot see and one discovery never
    fingerprinted, and neither is a reason to assume it loads weights (#899) or that its prefill figure is
    not a load (#930).
    """
    known = facts or {}
    start, end = since.astimezone(UTC).isoformat(), until.astimezone(UTC).isoformat()
    stamped: dict[str, dict[str, dict[str, Any]]] = {}
    for machine, models in summarise(rows, facts=known).items():
        fact = known.get(machine) or ServerFact()
        stamped[machine] = {
            model: asdict(replace(
                entry,
                engine_type=fact.engine_type,
                single_model_mode=fact.single_model_mode,
                single_model_inferred=fact.single_model_inferred,
            ))
            for model, entry in models.items()
        }
    return {
        "schema": CALIBRATION_SCHEMA,
        "source": {"base_url": base_url.rstrip("/"), "window_start": start, "window_end": end,
                   "rows": len(rows)},
        "machines": stamped,
    }


# --------------------------------------------------------------------------- the reader
async def read_rows(base: str, token: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Page the admin request route over a window, halving any slice that truncates.

    The route answers newest-first and cuts at 500 rows, so "ask for a day" silently returns the last
    500 turns of it. Every number this module writes is a quantile, and a quantile of the newest 500
    rows is not a quantile of the day — so a full batch means the slice was too big, and it is split
    rather than accepted. Same shape as `queue_guard._read_api` (#480).
    """
    import httpx

    rows: dict[int, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        async def _fetch(lo: datetime, hi: datetime) -> None:
            if hi - lo < timedelta(seconds=_API_MIN_SLICE_S):
                return
            query = {"from": lo.astimezone(UTC).isoformat(), "to": hi.astimezone(UTC).isoformat(),
                     "limit": _API_LIMIT}
            r = await client.get(f"{base.rstrip('/')}/admin/api/v1/analytics/requests",
                                 params=query, headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            batch = r.json()
            if len(batch) >= _API_LIMIT:
                mid = lo + (hi - lo) / 2
                await _fetch(lo, mid)
                await _fetch(mid, hi)
                return
            for item in batch:
                rows[int(item["id"])] = item

        step = timedelta(hours=1)
        cursor = since
        while cursor < until:
            await _fetch(cursor, min(cursor + step, until))
            cursor += step
    return sorted(rows.values(), key=lambda item: int(item["id"]))


async def read_server_facts(base: str, token: str) -> dict[str, ServerFact]:
    """`GET /admin/api/v1/servers` as `{server name: ServerFact}` (#899, extended by #930).

    The ledger rows carry a server's name, and the row that says what that server *is* lives on the Server
    record: `engine_type` is the family discovery fingerprinted from the endpoint's shape (#87), and
    `single_model_mode` is the setting that decides whether the warm gate can run there at all. This is the
    one read that answers "is this a machine that loads weights, and can it show us?", and it is one admin
    GET with nothing written.

    `?deleted=all` because the ledger window can hold traffic for a server that was revoked since, and its
    kind is still the kind that traffic went to. A name can appear twice when a tombstone and the live
    server that reused it are both in the answer — active names are unique case-insensitively (#677), so a
    repeat means exactly that — and the live row is the one whose fingerprint matches what is routing.
    A server this token cannot see is simply absent, which `sidecar_doc` records as unknown.
    """
    import httpx

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{base.rstrip('/')}/admin/api/v1/servers",
                             params={"deleted": "all"},
                             headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        servers = r.json()

    facts: dict[str, ServerFact] = {}
    for server in servers:
        name = server.get("name")
        if not name:
            continue
        if name in facts and server.get("deleted"):
            continue
        facts[name] = ServerFact(
            engine_type=server.get("engine_type"),
            single_model_mode=server.get("single_model_mode"),
            single_model_inferred=server.get("single_model_inferred"),
        )
    return facts


# --------------------------------------------------------------------------- what the summary says
def relay_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[tuple[str, str]]:
    """Machines whose recorded kind is one that never brings weights into memory (#899).

    Read off any pair on the machine, because `sidecar_doc` stamps the kind onto all of them. These are the
    rows whose `warm_gate_ms`, `prefill_ms` and `decode_ms` are a turn's timings rather than a box's costs,
    and a simulation that copies them is pricing a cost that does not exist on that machine.
    """
    found: dict[str, str] = {}
    for machine, models in machines.items():
        for entry in models.values():
            if entry.engine_type in NON_LOADING_ENGINE_KINDS:
                found[machine] = entry.engine_type
    return sorted(found.items())


def unknown_kind_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """Machines nothing here can name a kind for — never fingerprinted, or invisible to this token.

    Counted rather than assumed away: an empty relay list only means "every machine here is a box" if the
    reader also knows how many machines said nothing at all.
    """
    return sorted(machine for machine, models in machines.items()
                  if all(entry.engine_type is None for entry in models.values()))


def gate_sentence(entry: MeasuredModel) -> str:
    """The warm-gate phrase for one pair as it came out of the sidecar (#930).

    One place so the reader's summary and `sim_engine`'s start-up header cannot come to describe the same
    machine two ways.
    """
    return ServerFact(engine_type=entry.engine_type, single_model_mode=entry.single_model_mode,
                      single_model_inferred=entry.single_model_inferred).gate()


def _machines_by_gate(
    machines: dict[str, dict[str, MeasuredModel]], want: bool | None
) -> list[str]:
    """Machines whose every pair says the gate state `want` (#930).

    `False` names the boxes whose warm gate never runs; `True` those whose gate does; `None` those the
    sidecar knows nothing about. A machine is reported only when *all* its pairs agree, which they always
    do in a file this module wrote — the flag is stamped per machine — so disagreement would mean a
    hand-edited sidecar, and saying nothing is better than picking one pair at random.
    """
    return sorted(machine for machine, models in machines.items()
                  if models and all(entry.single_model_mode is want for entry in models.values()))


def gate_off_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """Machines with no warm gate: their load figures cannot exist, and their prefill figures may not be
    prefills (#930). Absence, not cheapness — #411's rule, applied to a column the machine never wrote."""
    return _machines_by_gate(machines, want=False)


def gate_unknown_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """Machines the sidecar cannot answer for, because their server row was not in the read (#930)."""
    return _machines_by_gate(machines, want=None)


def gate_inferred_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """Machines whose gate is on by inference rather than by anybody's word (#255, #930).

    Inference never turns the flag off, so "on" here can be a verdict an earlier window made and nobody
    has re-checked since. Worth naming beside the figures it is about to validate.
    """
    return sorted(machine for machine, models in machines.items()
                  if models and all(entry.single_model_mode and entry.single_model_inferred
                                    for entry in models.values()))


def _is_served(row: dict[str, Any]) -> bool:
    """A turn an engine actually worked on: not a refusal, and not the router's own arithmetic.

    One definition on purpose. `summarise` drops these rows from every quantity, and
    `prefill_blind_machines` below asks a question about the same population; if the two drifted, a machine
    could be called blind because of rows that never priced anything.
    """
    return int(row.get("status") or 0) < 400 and not row.get("router_work")


def prefill_blind_machines(rows: list[dict[str, Any]]) -> list[str]:
    """Machines with a prefill clock and **no token count at all**, so their rate cannot exist (#931).

    The rate is a duration over tokens, and the duration is easy to write: `monitor/analytics._derived`
    sets `prefill_ms = ttft_ms if prefill_clock else None`, which needs no token columns. A machine can
    therefore print an honest time-to-first-token and never print what it is a time-to-first-token *for*,
    and every `prefill=UNMEASURED` on it is a column that no length of window will ever fill.

    #928 ruling E moved what this line asks. Reporting no cached count used to mean the rate could not be
    sampled; it now means zero cached for the purposes of the rate, exactly as `monitor/analytics
    ._uncached_prompt` already treats it (#486), so an engine like LM Studio's (#437) is sampled over
    `prompt_tokens` and says so on the pair. What is left unsamplable is the machine that reports **no
    token count of either kind**, and that is what this names.

    Two exclusions keep the line honest, each with a test:

    * a machine with **no** `prefill_ms` rows is not listed. That is the sampling case, and the remedy there
      really is a longer window; naming it here would be the confusion this line exists to remove;
    * a machine whose `uncached_tokens` arrives as `0` is not listed. Zero is a real answer — the prompt was
      served entirely from cache, so nothing was computed — and dividing by it is undefined for a reason.
      Absence and zero stay apart.
    * rows that priced nothing (`_is_served`) are not counted, so a storm of refusals cannot make a machine
      look blind.

    Takes rows, not the sidecar: this is a property of the read, not of a server record, which is why it
    needs no schema field and `sim_engine` never sees it.
    """
    timed: set[str] = set()
    divided: set[str] = set()
    for row in rows:
        if not _is_served(row):
            continue
        machine = row.get("server_name")
        if not machine:
            continue
        prefill = row.get("prefill_ms")
        if prefill is not None and int(prefill) > 0:
            timed.add(machine)
        if row.get("uncached_tokens") is not None or row.get("prompt_tokens") is not None:
            divided.add(machine)
    return sorted(timed - divided)


def prompt_token_denominator_machines(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """Machines whose prefill rate was divided by the **whole prompt** because no cached count arrived (#928 E).

    The rate is an estimate, not a measured uncached count, and the direction of its error is fixed: a
    machine that served part of the prompt from its prefix cache and reported nothing has its cached work
    charged to it, so the figure reads slow. Naming the machine is what lets a reader decide whether to
    use it — #437's LM Studio family is the population, and on a fleet read most machines are not it.
    """
    return sorted(machine for machine, models in machines.items()
                  if any(entry.prefill_prompt_token_samples > 0 for entry in models.values()))


def measured_load_spreads(machines: dict[str, dict[str, MeasuredModel]]) -> list[str]:
    """One line per machine that measured more than one load window, low and high named (#899).

    No threshold, and that is deliberate. #899's own read is the argument against one: legitimate prefill on
    real engines spans 42 ms/1k to 17 642 ms/1k on a single machine, and a load ratio fires on a
    legitimate small weight beside a large one, so any band wide enough to admit what is real excludes
    nothing worth excluding. What does catch a figure is its own machine beside it — a 9 ms "model load"
    reads differently printed next to the 34 447 ms the same box took for a different weight — so this
    prints both extremes and the pair they belong to, and leaves the judgement where it belongs.
    """
    lines: list[str] = []
    for machine in sorted(machines):
        measured = [(entry.swap_ms_p50, model, entry.swap_samples)
                    for model, entry in machines[machine].items() if entry.swap_ms_p50 is not None]
        if len(measured) < 2:
            continue
        low = min(measured)
        high = max(measured)
        lines.append(f"{machine}: loads {_fmt(low[0])} ms ({low[1]}, n={low[2]}) .. {_fmt(high[0])} ms "
                     f"({high[1]}, n={high[2]}) over {len(measured)} pair(s)")
    return lines


def parse_window(spec: str) -> timedelta:
    """``"7d"`` / ``"36h"`` / ``"45m"`` -> a duration, the same unit vocabulary the admin pages use."""
    value, unit = spec[:-1], spec[-1:]
    if not value.isdigit() or unit not in _WINDOW_UNITS:
        raise ValueError(f"window {spec!r}: expected a number with d, h or m")
    return timedelta(**{_WINDOW_UNITS[unit]: int(value)})


def parse_bound(value: str) -> datetime:
    """One end of an absolute period (#929), as a UTC-aware instant.

    Restated from `monitor/analytics.parse_period_bound` for the reason `_MIN_TEXT_TOKENS` is restated:
    this module runs from a shell against a live router, without importing the package. The test suite
    pins the two so a reader and the route it reads cannot disagree about what `2026-12-14` means —
    a stamp with no offset is UTC, the clock the ledger is written on.
    """
    stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def parse_period(window: str, frm: str | None = None, to: str | None = None, *,
                 now: datetime | None = None) -> tuple[datetime, datetime]:
    """The period a read covers: an absolute `--from`/`--to` pair (#929), else `window` back from now.

    The flags exist because a lookback from now can only ever be *this* period, and the calibration
    has been cited for fleet-wide claims off one window. #910 comment 28040 read the fortnight before
    its own window and #899's relay signature walked back into view at 6 855 090.9 ms/1k — the same
    population the next window holds at one row. Two adjacent reads of a sliding window are one sample
    twice, so `read_rows` has always taken both ends and only the CLI could not name them.

    `--to` alone ends the period there and keeps the `window` length, which is how "the week before
    that release" is asked; `--from` alone runs to now. An end that is not after its start is refused
    rather than swapped: a reader that silently reverses a period reports a window nobody read.
    """
    until = parse_bound(to) if to else (now or datetime.now(UTC))
    since = parse_bound(frm) if frm else until - parse_window(window)
    if since >= until:
        raise ValueError(f"period ends before it starts: {since.isoformat()} .. {until.isoformat()}")
    return since, until


def _stamp(moment: datetime) -> str:
    """An instant the way this module's own output prints it: `2026-12-21T09:46Z`."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


def _span(since: datetime, until: datetime) -> str:
    """How long the period that was read is, in this module's own `d`/`h`/`m` vocabulary (#929).

    The header has to name the period, not the flag. `--window` is what was *asked for*, and over an
    absolute period that is a different number: `--window` left at its `7d` default under
    `--from 2026-11-30 --to 2026-12-07` reads seven days, and the same default under
    `--from 2026-11-16 --to 2026-12-07` reads twenty-one. Both printed `over 7d`.

    The print site carried a comment since #929 saying the window is "named as it was read, not as it was
    asked", and the f-string went on interpolating `args.window`; the test that was supposed to catch it
    only looked for the two stamps, which were right. So the duration is computed here, where a test can
    hold it to the period, rather than being a clause that reads correctly to anyone who does not run it.

    The unit is the largest one that divides the period exactly, so nothing here rounds: a 51-hour read
    says `51h`, not `2.1d`. A header whose job is to stop a reader trusting a duration has no business
    being a duration to one decimal place.
    """
    seconds = (until - since).total_seconds()
    for unit, size in (("d", 86_400.0), ("h", 3_600.0), ("m", 60.0)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds / size:.0f}{unit}"
    return f"{seconds:.0f}s"


def build_parser() -> argparse.ArgumentParser:
    """The CLI, factored out of `main` so a test can assert the flags exist and reach the reader."""
    ap = argparse.ArgumentParser(
        description="Read a live router's measured swap, generation and prefill timings (#411)."
    )
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--token-file", help="file holding the admin bearer token (never printed)")
    ap.add_argument("--window", default="7d", help="how far back to read: 24h, 7d, 45m")
    ap.add_argument("--from", dest="frm", default=None,
                    help="absolute period start (#929): 2026-12-14, 2026-12-14T09:46, or a full ISO "
                         "instant. No offset means UTC. Overrides --window's start; given alone the "
                         "period runs to now")
    ap.add_argument("--to", default=None,
                    help="absolute period end (#929), same shape; omitted means now. Given without "
                         "--from it ends the period there and keeps --window's length — which is how "
                         "the week before a read you already made is asked for")
    ap.add_argument("--out", default="calibration.json")
    ap.add_argument("--server", action="append", default=[],
                    help="keep only these server names (repeatable). The route scopes by viewer, not "
                         "by server, so this is a local filter over the fleet window.")
    return ap


def main() -> None:
    args = build_parser().parse_args()

    token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else ""
    if not token:
        raise SystemExit("no admin token: pass --token-file")
    try:
        since, until = parse_period(args.window, args.frm, args.to)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    # The cheap read first: one GET that says what each machine *is*, so a bad token or a wrong base URL
    # fails here rather than after a window's worth of paging, and so the ledger's numbers are written
    # down with their provenance rather than without (#899).
    facts = asyncio.run(read_server_facts(args.base_url, token))
    rows = asyncio.run(read_rows(args.base_url, token, since, until))
    if args.server:
        wanted = set(args.server)
        rows = [r for r in rows if r.get("server_name") in wanted]
    doc = sidecar_doc(rows, base_url=args.base_url, since=since, until=until, facts=facts)
    save(Path(args.out), doc)

    machines = load(Path(args.out))
    # The period is named by what was read, never by the flag: `--window`'s value and the ends in the file
    # are different numbers as soon as `--from`/`--to` are given (#929).
    print(f"#411 calibration: {len(rows)} rows over {_span(since, until)} ({_stamp(since)} .. {_stamp(until)}) "
          f"from {args.base_url.rstrip('/')} -> {args.out}", flush=True)
    for machine in sorted(machines):
        for model in sorted(machines[machine]):
            print(f"  {machines[machine][model].report()}", flush=True)
    relays = relay_machines(machines)
    if relays:
        print(f"  {len(relays)} machine(s) never load weights: "
              f"{', '.join(f'{machine} ({kind})' for machine, kind in relays)}", flush=True)
        print("    Their rows are a turn's timings, not a load window or a prefill rate.", flush=True)
        print("    sim_engine names the kind too and calibrates from them anyway: #900 ruled warn, "
              "not refuse (29355).", flush=True)
    unknown = unknown_kind_machines(machines)
    if unknown:
        print(f"  {len(unknown)} machine(s) have no engine kind recorded (never fingerprinted, or not "
              f"visible to this token): {', '.join(unknown)}", flush=True)
    # #930: the kind says what a machine is; this says what its ledger can contain. `warm_gate_ms` is
    # stamped only under `if ch.server.single_model_mode …` (proxy/router.py:4963), so on a machine
    # without the flag a model load has no column of its own and reaches the reader inside `ttft_ms`,
    # which the prefill predicate then divides by tokens (#928).
    gateless = gate_off_machines(machines)
    if gateless:
        print(f"  {len(gateless)} machine(s) have no warm gate, so no load figure can exist on them and "
              f"their prefill rows are refused rather than read: {', '.join(gateless)}", flush=True)
        print("    Absence, not cheapness (#411): their empty load column is not evidence they never "
              "swap. #928 D is the ruling that refuses their time-to-first-token as a prefill, because a "
              "load has no column of its own there to tell it apart from the wait.", flush=True)
    unseen = gate_unknown_machines(machines)
    if unseen:
        print(f"  {len(unseen)} machine(s) have no gate state recorded (server not in this token's "
              f"server list): {', '.join(unseen)}", flush=True)
    inferred = gate_inferred_machines(machines)
    if inferred:
        print(f"  {len(inferred)} machine(s) have their gate on by inference, not by anybody's word — "
              f"inference never turns it off, so this is an earlier verdict standing (#255): "
              f"{', '.join(inferred)}", flush=True)
    spreads = measured_load_spreads(machines)
    if spreads:
        print("  measured load windows per machine, both extremes named (compare a pair with its own "
              "box):", flush=True)
        for line in spreads:
            print(f"      {line}", flush=True)
    unpriced = [entry for models in machines.values() for entry in models.values()
                if entry.swap_ms_p50 is None]
    if unpriced:
        # #411's own instruction: a model with no traffic has no measurement, and saying so is the
        # reader's job rather than the simulation's surprise. #930 splits the reason in two, because the
        # two read differently: "the window held no load window" is a sampling fact, "no warm gate runs
        # here" is a fact about the machine, and only the first is fixed by reading a longer window.
        blind = sum(1 for entry in unpriced if entry.single_model_mode is False)
        reason = ("the window held no non-zero warm_gate_ms row for them" if not blind
                  else f"{blind} of them are on machines with no warm gate at all, so none can (#930)")
        print(f"  {len(unpriced)} pair(s) report swap=UNMEASURED: {reason}; sim_engine will name its "
              f"authored constant instead.", flush=True)

    token_blind = prefill_blind_machines(rows)
    if token_blind:
        # The same class of sentence as the gate lines above, aimed at the second quantity (#931), with
        # its population narrowed by #928 E: reporting no *cached* count is now sampled over the prompt,
        # so what is left here is the machine that reports no token count of either kind.
        print(f"  {len(token_blind)} machine(s) write a prefill clock and no token count at all, so no "
              f"prefill rate can be sampled on them: {', '.join(token_blind)}", flush=True)
        print("    Their `prefill_ms` is a real duration with nothing to divide it by (#216's denominator). "
              "Read a machine that reports prompt tokens, or benchmark it (#413).", flush=True)
    estimate = prompt_token_denominator_machines(machines)
    if estimate:
        # E's cost, said where the number is printed: these rates are over the whole prompt, so a silent
        # cache hit is charged as work and the figure reads slow rather than wrong.
        print(f"  {len(estimate)} machine(s) report no cached count, so their prefill rate is over the "
              f"whole prompt — an estimate that charges a silent cache hit as work (#486, #437): "
              f"{', '.join(estimate)}", flush=True)


if __name__ == "__main__":
    main()
