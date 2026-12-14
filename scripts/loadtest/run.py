"""CLI for the router OpenAI-endpoint load tests (#92-#101): every request style the router serves.

Modes: list / probe / random / stress / soak / batchsoak / features / reasoning / realtime / secprobe,
and `streamprobe` (#434) — not a load mode but an evidence probe: it decides whether one engine family
earns the stream-to-upstream lever.
Auth + connection settings are shared by every subcommand. The base URL and client key come from CLI
flags or the ``BUNCHA_AI_BASE_URL`` / ``BUNCHA_AI_API_KEY`` environment variables; a key can also be
read from a file (``--key-file``) so it never lands in shell history. Two ways to ask for no key:
``secprobe`` (#195) needs none by nature — it sends only GETs and HEADs to prove no HTTP path serves a
config file, so a security pass never depends on minting a credential against the instance under test;
and any inference mode with ``--no-key`` (#208) asks the router's **anonymous tier** — a request with no
credential at all, which is the only way to load-measure ``allow_anonymous_access``.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from pathlib import Path
from typing import Any

from .batchsoak import LiveSampler, cmd_batchsoak
from .client import DEFAULT_BASE_URL, RouterClient
from .commands import CHAT_PROMPT, cmd_list, cmd_probe, cmd_random, cmd_soak, cmd_stress
from .features import cmd_features
from .realtime import _RealtimeConnection, cmd_realtime
from .reasoning import DEFAULT_EFFORTS, DEFAULT_KNOB, REASONING_PROMPT, cmd_reasoning
from .secprobe import cmd_secprobe
from .streamprobe import DEFAULT_PROMPT, cmd_streamprobe

# #195: one mode needs no client key, because it authenticates nothing and generates nothing — it only
# GETs and HEADs the paths a scraper hunts. Requiring a key there would make the security pass depend on
# minting a credential against the instance being tested.
KEYLESS_MODES = frozenset({"secprobe"})


def _pct_arg(text: str) -> float:
    """Validate a 0..100 percentage ratio: --stream-pct (#126) and --bare-pct (#200)."""
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number 0..100, got {text!r}") from exc
    if not 0.0 <= value <= 100.0:
        raise argparse.ArgumentTypeError(f"must be within 0..100, got {value}")
    return value


def _add_seed(parser: argparse.ArgumentParser) -> None:
    """`--seed` (#250), added only to the modes that actually draw.

    Absent keeps the behaviour every run has always had — an unseeded `random.Random()`, so a soak
    samples the machine rather than one sequence. Present fixes the pick sequence, which is what makes
    two reports comparable and lets someone reproduce a failure ("run this and you get what I got"):
    the header prints the seed, and pasting that number back draws the same picks over the same surface.

    Modes that never draw (`realtime` asks for the same prompt at the same cap in the same order; `list`,
    `probe`, `features`, `reasoning`, `secprobe` do likewise) deliberately have no such flag — a seed
    they could not honour would read like a reproducibility knob that silently does nothing.
    """
    parser.add_argument(
        "--seed", type=int, default=None, metavar="N",
        help="fix the random picks so this run can be repeated and its report compared (#250). "
             "Absent keeps today's unseeded draw; the seed is echoed in the report header",
    )


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", default=os.environ.get("BUNCHA_AI_BASE_URL", DEFAULT_BASE_URL))
    common.add_argument("--api-key", help="client key (sk-lr-…); falls back to BUNCHA_AI_API_KEY")
    common.add_argument("--key-file", help="read the client key from this file (avoids shell history)")
    # #208: a run whose credential status is unknown measures nothing, so `--no-key` cannot ride along
    # with a flag that names one. An `BUNCHA_AI_API_KEY` left in the operator's shell is *not* such a
    # flag — `--no-key` overrides it, and the report header names whichever mode actually ran.
    common.add_argument(
        "--no-key", dest="no_key", action="store_true",
        help="send no credential at all, so the request lands on the router's anonymous tier (#208): "
             "needs `allow_anonymous_access` on and at least one `share_scope == all` server, or every "
             "request answers 401 missing_key",
    )
    common.add_argument("--timeout", type=float, default=120.0, help="per-request timeout, seconds")
    common.add_argument("--insecure", action="store_true", help="skip TLS verification (https servers)")
    common.add_argument("--prompt", default=CHAT_PROMPT)
    common.add_argument("--stream", action="store_true", help="exercise the SSE streaming path")
    common.add_argument(
        "--filter", help="restrict the model surface to ids/servers containing this substring",
    )
    common.add_argument(
        "--out", help="append the whole run to this file, flushed per write "
        "(no shell redirection needed — survives harness reclamation of the console)",
    )

    parser = argparse.ArgumentParser(prog="loadtest", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", parents=[common], help="enumerate advertised models and their chosen route")
    sub.add_parser("probe", parents=[common], help="sequential probe: one request to every model")

    p_random = sub.add_parser("random", parents=[common], help="random probe: random model each iteration")
    p_random.add_argument("--iterations", type=int, default=50)
    p_random.add_argument("--report-every", type=int, default=10)
    _add_seed(p_random)

    p_stress = sub.add_parser("stress", parents=[common], help="concurrency stress across the model surface")
    p_stress.add_argument("--requests", type=int, default=200)
    p_stress.add_argument("--concurrency", type=int, default=16)
    _add_seed(p_stress)
    p_stress.add_argument(
        "--stream-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed transport run (#126): ~PCT%% of chat requests ride SSE, the rest JSON (embeddings are "
             "always non-stream); replaces --stream, splits the report's stats per transport",
    )
    p_stress.add_argument(
        "--bare-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed model-id run (#200): ~PCT%% of requests address the model bare (unqualified, resolved across every authorized server hosting it and then a uniquely-named profile), the rest use the advertised namespaced id; splits the report's stats per id form",
    )

    p_features = sub.add_parser(
        "features", parents=[common],
        help="single-feature modes: short|long|image|tools|queue — each request tests exactly one feature",
    )
    p_features.add_argument(
        "--feature", action="append", choices=["short", "long", "image", "tools", "queue"],
        help="repeatable to pick sections (default: all five)",
    )
    p_features.add_argument(
        "--context-tokens", type=int, default=2048,
        help="long mode: approximate prompt size in tokens (default 2048)",
    )
    p_features.add_argument(
        "--parallel", type=int, default=8,
        help="queue mode: simultaneous identical requests per model (default 8)",
    )

    p_reason = sub.add_parser(
        "reasoning", parents=[common],
        help="reasoning-effort comparison: SAME question x each effort, per model, both transports",
    )
    p_reason.add_argument("--question", default=REASONING_PROMPT,
                          help="fixed question asked at every effort (kept constant by design)")
    p_reason.add_argument("--efforts", default=",".join(DEFAULT_EFFORTS),
                          help="comma-separated effort levels (default low,medium,high)")
    p_reason.add_argument("--max-tokens", type=int, default=1024,
                          help="generous output cap so effort can express itself (default 1024)")
    p_reason.add_argument("--knob", default=DEFAULT_KNOB,
                          help="request field carrying the effort; override for engine-specific equivalents")

    p_realtime = sub.add_parser(
        "realtime", parents=[common],
        help="realtime websocket mode: /v1/realtime sessions, concurrency, sustained + reconnects, "
             "compared against both HTTP styles",
    )
    p_realtime.add_argument("--turns", type=int, default=2,
                            help="style-comparison turns per model (default 2)")
    p_realtime.add_argument("--concurrency", type=int, default=8,
                            help="simultaneous sessions per model in the concurrent section (default 8)")
    p_realtime.add_argument("--sessions", type=int, default=4,
                            help="sessions held open in the sustained section (default 4)")
    p_realtime.add_argument("--duration", type=float, default=30.0,
                            help="seconds of sustained session load (default 30)")
    p_realtime.add_argument("--max-tokens", type=int, default=128,
                            help="output cap applied identically to all three styles (default 128)")

    p_soak = sub.add_parser("soak", parents=[common], help="long soak with periodic stability summaries")
    p_soak.add_argument("--duration", type=float, default=3600.0, help="seconds to keep loading (default 1h)")
    _add_seed(p_soak)
    p_soak.add_argument("--concurrency", type=int, default=8)
    p_soak.add_argument(
        "--stream-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed transport soak (#126): ~PCT%% of chat requests ride SSE, the rest JSON (embeddings are "
             "always non-stream); replaces --stream, splits the report's stats per transport",
    )
    p_soak.add_argument(
        "--bare-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed model-id run (#200): ~PCT%% of requests address the model bare (unqualified, resolved across every authorized server hosting it and then a uniquely-named profile), the rest use the advertised namespaced id; splits the report's stats per id form",
    )
    p_soak.add_argument("--report-interval", type=float, default=30.0)
    p_soak.add_argument("--delay", type=float, default=0.0, help="per-request delay, seconds (rate limiter)")
    p_soak.add_argument(
        "--failfast-after", type=int, default=8,
        help="consecutive failures that arm the fail-fast attempt cap (default 8)",
    )
    p_soak.add_argument(
        "--failfast-timeout", type=float, default=70.0,
        help="per-attempt cap while failed-fast is armed, seconds (default 70s — above the router's "
             "60s queue timeout so a legitimate queue drain is not tallied as a stall, #134)",
    )
    p_soak.add_argument(
        "--cool-off", type=float, default=60.0,
        help="base seconds a repeatedly-failing model is skipped from picks (0 disables)",
    )
    p_soak.add_argument(
        "--cool-off-after", type=int, default=3,
        help="consecutive failures on one model before it cools off (default 3)",
    )
    p_soak.add_argument(
        "--cool-off-max", type=float, default=900.0,
        help="cap for the escalating cool-off window: each successive cool-off of the same model "
             "doubles the window, capped here, reset by the model's next success (#134, default 900s)",
    )
    p_soak.add_argument(
        "--stream-stall-timeout", type=float, default=30.0,
        help="SSE inter-chunk stall guard after the first byte, seconds (0 disables). Arms only "
             "after time-to-first-byte, so queue-parked streams are never cut (#134, default 30s)",
    )

    p_batch = sub.add_parser(
        "batchsoak", parents=[common],
        help="batch-affinity soak for single-model-mode servers: sticky model phases (per worker, or "
             "shared across the pool/lane with --pool-phase), warm-up sweep, periodic gate-collision "
             "bursts, quiet drain, opt-in per-server attribution",
    )
    _add_seed(p_batch)
    p_batch.add_argument("--duration", type=float, default=3600.0, help="seconds to keep loading (default 1h)")
    p_batch.add_argument("--concurrency", type=int, default=2, help="steady sticky workers (default 2)")
    p_batch.add_argument(
        "--per-server-concurrency", type=int, default=0, metavar="N",
        help="per-server fairness (#200): replace the shared pool with one lane per server, N sticky "
             "workers each, so offered load tracks servers instead of how many ids each server "
             "advertises. A lane offers only its own server's ids; virtual profiles are spread "
             "round-robin across lanes; bursts are spread one target per lane. 0 (default) keeps the "
             "shared --concurrency pool",
    )
    p_batch.add_argument(
        "--lane-pin", choices=("qualified", "bare"), default="qualified", metavar="MODE",
        help="id form inside fairness lanes (#200): 'qualified' (default) sends only `<server>/<model>`, "
             "which is what holds a lane to its server (a --bare-pct alongside is ignored); 'bare' "
             "applies --bare-pct inside the lanes too, so placement becomes the router's own choice and "
             "a lane's numbers are offered load only. Ignored without a fairness lane",
    )
    p_batch.add_argument(
        "--fair-server", dest="per_server_concurrency", action="store_const", const=1,
        help="shorthand for --per-server-concurrency 1: exactly one steady worker per server, plus "
             "the per-lane report (#200)",
    )
    p_batch.add_argument("--report-interval", type=float, default=30.0)
    p_batch.add_argument("--delay", type=float, default=6.0, help="minimum seconds between a worker's requests")
    p_batch.add_argument("--jitter", type=float, default=4.0, help="extra random 0..jitter seconds on the delay")
    p_batch.add_argument("--sticky-min", type=int, default=15, help="requests per model phase (minimum)")
    p_batch.add_argument("--sticky-max", type=int, default=28, help="requests per model phase (maximum)")
    p_batch.add_argument(
        "--pool-phase", action="store_true",
        help="shared batch phase (#363): the whole pool — or, with --fair-server, each lane — serves ONE "
             "model at a time and moves to the next model together when the phase ends. The shape a "
             "single_model_mode engine batches, and the only way such a fleet reaches 10 req/min; the "
             "default sticks each worker on its own model, which offers N models at once and measures "
             "gate churn (#333's subject) rather than throughput (#312/#321's)",
    )
    p_batch.add_argument(
        "--phase-seconds", type=float, default=0.0, metavar="S",
        help="end a phase after S seconds instead of after --sticky-min..--sticky-max requests (#363). "
             "A request budget cannot end when throughput is what is measured — a slow engine never "
             "completes the budget, so the report says model_switches=0 over continuous swapping. "
             "0 (default) keeps the request-count form, so existing --seed runs stay comparable",
    )
    p_batch.add_argument("--max-tokens", type=int, default=24, help="output cap for steady/burst requests")
    p_batch.add_argument(
        "--no-warmup", dest="warm_up", action="store_false",
        help="skip the sequential warm-up sweep that loads every pool model once before the timed phase",
    )
    p_batch.set_defaults(warm_up=True)
    p_batch.add_argument(
        "--burst-every", type=float, default=300.0,
        help="seconds between gate-collision bursts (0 disables the burst loop)",
    )
    p_batch.add_argument("--burst-k", type=int, default=4, help="concurrent burst requests on distinct models")
    p_batch.add_argument(
        "--quiet", type=float, default=30.0,
        help="stop issuing this many seconds before the deadline (quiet drain window)",
    )
    p_batch.add_argument(
        "--drain-grace", type=float, default=120.0,
        help="max extra seconds to wait for in-flight requests to land before abandoning them",
    )
    p_batch.add_argument(
        "--no-weight", dest="weighted", action="store_false",
        help="uniform model picks instead of the default size-hint weighting (<=3B x3, mid x2, >=20B x1)",
    )
    p_batch.set_defaults(weighted=True)
    p_batch.add_argument("--cool-off", type=float, default=60.0, help="base cool-off window, seconds (0 disables)")
    p_batch.add_argument("--cool-off-after", type=int, default=3)
    p_batch.add_argument(
        "--cool-off-max", type=float, default=900.0,
        help="cap for the escalating cool-off window (#134, default 900s)",
    )
    p_batch.add_argument(
        "--retry-after-max", type=float, default=30.0,
        help="wait-and-retry-once when a refusal carries a Retry-After hint within this many seconds "
             "(#182, default 30s; 0 disables and books every refusal)",
    )
    p_batch.add_argument("--failfast-after", type=int, default=8)
    p_batch.add_argument(
        "--failfast-timeout", type=float, default=70.0,
        help="per-attempt cap while failed-fast is armed (default 70s — above the router's 60s queue "
             "timeout so a legitimate queue drain is not tallied as a stall, #134)",
    )
    p_batch.add_argument(
        "--admin-token", default=os.environ.get("BUNCHA_AI_ADMIN_TOKEN"),
        help="optional admin bearer token (or BUNCHA_AI_ADMIN_TOKEN): samples the read-only "
             "GET /admin/api/v1/analytics/live at every checkpoint for per-server attribution",
    )
    p_batch.add_argument(
        "--json-out", help="append one JSON stats line per checkpoint to this file (machine-readable soak)",
    )
    p_batch.add_argument(
        "--stream-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed transport batchsoak (#126): ~PCT%% of chat requests ride SSE, the rest JSON (embeddings "
             "are never eligible); replaces --stream, splits checkpoints and --json-out stats per transport",
    )
    p_batch.add_argument(
        "--bare-pct", type=_pct_arg, default=None, metavar="PCT",
        help="mixed model-id run (#200): ~PCT%% of requests address the model bare (unqualified, resolved across every authorized server hosting it and then a uniquely-named profile), the rest use the advertised namespaced id; splits the report's stats per id form (the warm-up sweep always uses the advertised id, so every server loads the "
             "model it serves)",
    )
    p_batch.add_argument(
        "--stream-stall-timeout", type=float, default=30.0,
        help="SSE inter-chunk stall guard after the first byte, seconds (0 disables) (#134, default 30s)",
    )

    p_sec = sub.add_parser(
        "secprobe", parents=[common],
        help="security probe (#195): GET/HEAD only, no key, no inference — proves no path serves "
             ".env, .git, the database or another config file on a live instance",
    )
    p_sec.add_argument(
        "--probe-timeout", type=float, default=10.0,
        help="per-request timeout, seconds (default 10: this mode never waits on inference)",
    )
    p_sec.add_argument(
        "--path", dest="extra_paths", action="append", default=[], metavar="PATH",
        help="repeatable: probe one more path than the built-in battery, e.g. "
             "--path '/.env.production.local' or --path '/server-status'",
    )
    p_sec.add_argument(
        "--no-head", dest="head_pass", action="store_false",
        help="skip the HEAD pass over the battery (it doubles the request count; the GET pass is the "
             "one that reads bodies)",
    )
    p_sec.set_defaults(head_pass=True)
    p_sec.add_argument(
        "--admin-token", default=os.environ.get("BUNCHA_AI_ADMIN_TOKEN"),
        help="admin bearer token (or BUNCHA_AI_ADMIN_TOKEN), used only by --engine-addresses to read "
             "GET /admin/api/v1/servers and /settings (#289); the rest of this mode asks for no "
             "credential at all",
    )
    p_sec.add_argument(
        "--engine-addresses", dest="engine_addresses", action="store_true",
        help="classify the stored engine host of every direct server against the engine-address policy "
             "(#289), from this machine's resolver, so a host whose DNS answer has moved into a "
             "forbidden range is reported before the router's health cycle takes that server out of "
             "rotation. Needs --admin-token; without it the pass prints that it was skipped",
    )
    p_sec.set_defaults(engine_addresses=False)
    p_sec.add_argument(
        "--json-out", help="append one JSON record for the run to this file: per-verdict counts and every "
                           "finding, so a security pass leaves a machine-readable artifact in the report "
                           "instead of only console text (#195)",
    )

    p_lever = sub.add_parser(
        "streamprobe", parents=[common],
        help="stream-to-upstream evidence probe (#434): one model, one prompt, three legs — the lever off, "
             "the lever on, and the caller streaming — and a verdict on whether that engine family has "
             "earned the lever by default",
    )
    p_lever.add_argument(
        "--server", required=True, metavar="NAME-OR-ID",
        help="the server to measure: its name (the advertised id prefix) or its numeric id. The lever is "
             "moved on this row only, and put back afterwards",
    )
    p_lever.add_argument(
        "--model", metavar="PUBLIC-ID",
        help="the model to ask (defaults to the first advertised id on --server, so the run cannot drift "
             "onto another machine hosting the same model)",
    )
    p_lever.set_defaults(prompt=DEFAULT_PROMPT)
    p_lever.add_argument(
        "--prompt-file", metavar="PATH",
        help="ask the prompt in this file instead of the built-in one. A long prompt is worth sending: the "
             "engine's stream then has many chunks, which is the shape reassembly is being tested on",
    )
    p_lever.add_argument("--max-tokens", type=int, default=128,
                         help="output cap for the three legs (default 128: enough chunks to reassemble)")
    p_lever.add_argument(
        "--temperature", type=float, default=0.0,
        help="sent on every leg so the three answers can be compared as text (default 0; a temperature "
             "above that makes the verdict inconclusive rather than wrong)",
    )
    p_lever.add_argument("--reps", type=int, default=3,
                         help="requests per leg (default 3 — one answer proves the shape, three prove it twice)")
    p_lever.add_argument(
        "--admin-token", default=os.environ.get("BUNCHA_AI_ADMIN_TOKEN"),
        help="admin bearer token (or BUNCHA_AI_ADMIN_TOKEN): reads the server row and moves "
             "stream_to_upstream for legs B and C. Must be the server's **owner** — #434's authority rule "
             "is that a non-owner may turn the lever off and not on",
    )
    p_lever.add_argument(
        "--token-file", help="read the admin token from this file (avoids shell history)",
    )
    p_lever.add_argument(
        "--log-file", metavar="PATH",
        help="the router's own log, read for the engagement lines. `stream_answer_reassembled` is written "
             "at DEBUG, so the router must be running at that level (BUNCHA_AI_LOG_LEVEL=debug) for a run "
             "to confirm the engine really streamed; without this the verdict says engagement is "
             "unconfirmed rather than claiming it (#159's invisibility is why this needs the log at all)",
    )
    p_lever.add_argument(
        "--request-timeout", type=float, default=600.0,
        help="per-request cap for the three legs (default 600s, above the router's queue ceiling so a "
             "queued answer is measured and not hung up on — #409)",
    )
    p_lever.add_argument(
        "--retry-after-max", type=float, default=30.0,
        help="defer a refusal once when its Retry-After is within this many seconds (#182; 0 books every "
             "refusal instead)",
    )
    p_lever.add_argument(
        "--json-out", help="append one JSON record for the run to this file: the three legs, the log "
                           "counts, the verdict and its reasons, so the evidence a family default was "
                           "earned on survives the console",
    )

    return parser


def _resolve_api_key(args: argparse.Namespace) -> str | None:
    """The credential to send, or the empty string for the anonymous tier.

    Order is explicit flag, key file, then ``BUNCHA_AI_API_KEY``. `--no-key` (#208) returns the empty
    string ahead of all three: an env var left in the operator's shell must not silently turn a run
    they asked to be keyless back into a credentialed one — the tier being measured is the whole point.
    """
    if getattr(args, "no_key", False):
        return ""
    if args.key_file:
        with open(args.key_file, encoding="utf-8") as fh:
            return fh.read().strip()
    if args.api_key:
        return args.api_key.strip()
    env_key = os.environ.get("BUNCHA_AI_API_KEY")
    if env_key:
        return env_key.strip()
    return None


async def _dispatch(client: RouterClient, args: argparse.Namespace, json_file: Any = None) -> int:
    if args.command == "list":
        return await cmd_list(client, model_filter=args.filter)
    if args.command == "probe":
        return await cmd_probe(client, prompt=args.prompt, stream=args.stream, model_filter=args.filter)
    if args.command == "random":
        return await cmd_random(
            client, iterations=args.iterations, prompt=args.prompt, stream=args.stream,
            report_every=args.report_every, model_filter=args.filter, seed=args.seed,
        )
    if args.command == "stress":
        return await cmd_stress(
            client, requests=args.requests, concurrency=args.concurrency,
            prompt=args.prompt, stream=args.stream, model_filter=args.filter,
            stream_pct=args.stream_pct, bare_pct=args.bare_pct, seed=args.seed,
        )
    if args.command == "features":
        return await cmd_features(
            client, features=args.feature, stream=args.stream, context_tokens=args.context_tokens,
            parallel=args.parallel, model_filter=args.filter,
        )
    if args.command == "reasoning":
        efforts = [e.strip() for e in args.efforts.split(",") if e.strip()]
        if not efforts:
            print("--efforts parsed empty — nothing to compare")
            return 1
        return await cmd_reasoning(
            client, question=args.question, knob=args.knob, efforts=efforts, max_tokens=args.max_tokens,
            stream=args.stream, model_filter=args.filter,
        )
    if args.command == "soak":
        return await cmd_soak(
            client, duration=args.duration, concurrency=args.concurrency, prompt=args.prompt,
            stream=args.stream, report_interval=args.report_interval, delay=args.delay,
            model_filter=args.filter, failfast_after=args.failfast_after,
            failfast_timeout=args.failfast_timeout, cool_off=args.cool_off,
            cool_off_after=args.cool_off_after, cool_off_max=args.cool_off_max,
            stream_pct=args.stream_pct, bare_pct=args.bare_pct, seed=args.seed,
        )
    if args.command == "batchsoak":
        sampler = (
            LiveSampler(args.base_url, args.admin_token, verify=not args.insecure)
            if args.admin_token else None
        )
        return await cmd_batchsoak(
            client, duration=args.duration, concurrency=args.concurrency, prompt=args.prompt,
            stream=args.stream, report_interval=args.report_interval, delay=args.delay,
            jitter=args.jitter, sticky_min=args.sticky_min, sticky_max=args.sticky_max,
            max_tokens=args.max_tokens, warm_up=args.warm_up, burst_every=args.burst_every,
            burst_k=args.burst_k, quiet=args.quiet, drain_grace=args.drain_grace,
            weighted=args.weighted, model_filter=args.filter, cool_off=args.cool_off,
            cool_off_after=args.cool_off_after, cool_off_max=args.cool_off_max,
            failfast_after=args.failfast_after,
            failfast_timeout=args.failfast_timeout, sampler=sampler, json_file=json_file,
            stream_pct=args.stream_pct, bare_pct=args.bare_pct,
            retry_after_max=args.retry_after_max,
            per_server_concurrency=args.per_server_concurrency, lane_pin=args.lane_pin,
            seed=args.seed, pool_phase=args.pool_phase, phase_seconds=args.phase_seconds,
        )
    return 2


# Fairness mode sizes workers per lane, but the lane count only exists after /v1/models — an
# underestimate here would throttle offered load, which is the very thing the mode measures.
_LANE_CEILING = 16


def _auth_note(api_key: str) -> str:
    """The report line that names the credential tier this run actually drove (#208).

    The anonymous tier is a different routing subject: it queues at rank 10, below every credentialed
    combination, reaches only `share_scope == all` servers, and carries no key or user in the request
    log. So a keyless soak and a credentialed one of the same shape measure different things, and a
    reader must be able to tell them apart from the report alone — the same reason the seed is echoed.
    """
    if api_key:
        return "auth: client key — the credentialed tiers (queue ranks 1..9)"
    return ("auth: KEYLESS — the router's anonymous tier (rank 10, share_scope==all servers only, "
            "no key_id/user_id in the ledger; #208)")


async def _run(args: argparse.Namespace, api_key: str, json_file: Any = None) -> int:
    print(_auth_note(api_key))
    # burstsoak bursts ride on top of the steady workers, so the pool must cover both at once.
    steady = getattr(args, "concurrency", 8)
    fairness = getattr(args, "per_server_concurrency", 0)
    if fairness > 0:
        steady = fairness * _LANE_CEILING  # a ceiling, not a reservation: httpx opens sockets lazily
    max_connections = max(1, steady + getattr(args, "burst_k", 0))
    async with RouterClient(
        base_url=args.base_url, api_key=api_key, timeout=args.timeout,
        max_connections=max_connections, verify=not args.insecure,
        # #134: soak-style commands arm the SSE stall guard; others leave it disabled (attr absent).
        stream_stall_s=getattr(args, "stream_stall_timeout", 0.0),
    ) as client:
        if args.command == "realtime":
            # The realtime mode owns its websocket connections (a websocket IS a session — no
            # pool to reuse); the HTTP client still enumerates models and drives the compared
            # plain/SSE styles.
            rt = _RealtimeConnection(args.base_url, api_key, timeout=args.timeout,
                                     verify=not args.insecure, max_tokens=args.max_tokens)
            return await cmd_realtime(
                client, rt, prompt=args.prompt, turns=args.turns, concurrency=args.concurrency,
                sessions=args.sessions, duration=args.duration, model_filter=args.filter,
            )
        return await _dispatch(client, args, json_file)


class _Tee:
    """Mirror every write to a console stream into a shared file handle, flushing per write (#94).

    Redirecting stdout to a file makes Python block-buffer it; a long soak reclaimed mid-run
    loses every buffered checkpoint (this is exactly what buried the first 2-hour soak). The tee
    puts each line on disk the moment it is printed, so --out needs no shell redirection at all.
    """

    def __init__(self, stream: Any, file: Any) -> None:
        self._stream = stream
        self._file = file

    def write(self, data: str) -> int:
        self._stream.write(data)
        self._file.write(data)
        self._stream.flush()
        self._file.flush()
        return len(data)

    def flush(self) -> None:
        self._stream.flush()
        self._file.flush()

    def isatty(self) -> bool:
        return False


def _execute(args: argparse.Namespace, api_key: str, json_file: Any = None) -> int:
    try:
        if args.command in KEYLESS_MODES:
            # secprobe owns its own plain httpx client: no key to carry, no model pool to size, and no
            # inference transport to reuse (#195).
            return asyncio.run(cmd_secprobe(
                args.base_url, request_timeout=args.probe_timeout, verify=not args.insecure,
                extra_paths=tuple(args.extra_paths), head_pass=args.head_pass, json_file=json_file,
                admin_token=args.admin_token, engine_addresses=args.engine_addresses,
            ))
        if args.command == "streamprobe":
            # #434's probe owns its two clients (an admin one and an inference one) and reads raw bodies:
            # the verdict compares answer text, which `RouterClient` deliberately does not keep.
            return asyncio.run(cmd_streamprobe(
                args.base_url, api_key=api_key, admin_token=args.admin_token, server=args.server,
                model=args.model, prompt=args.prompt, max_tokens=args.max_tokens,
                temperature=args.temperature, reps=args.reps, verify=not args.insecure,
                request_timeout=args.request_timeout, log_file=args.log_file,
                retry_after_max=args.retry_after_max, json_file=json_file,
            ))
        return asyncio.run(_run(args, api_key, json_file))
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # #126: --stream is the all-or-nothing legacy knob; --stream-pct is the mixed one — pick one.
    if getattr(args, "stream_pct", None) is not None and args.stream:
        parser.error("--stream and --stream-pct are mutually exclusive: choose one transport policy")
    if getattr(args, "no_key", False) and (args.api_key or args.key_file):
        parser.error("--no-key sends no credential and --api-key/--key-file send one: pick the tier to "
                     "measure (#208)")
    if args.command == "streamprobe":
        # Two credentials for two surfaces: a client key for the three legs, and an admin token to move the
        # server's lever. Neither is printed by anything in this mode (#338's repro discipline aside, this
        # one is a measurement rather than a loop).
        if args.token_file:
            args.admin_token = Path(args.token_file).read_text(encoding="utf-8").strip()
        if not args.admin_token:
            parser.error("streamprobe needs an admin token: --admin-token, BUNCHA_AI_ADMIN_TOKEN, or "
                         "--token-file. It moves stream_to_upstream on the server row, and only that "
                         "server's owner may turn the lever on (#434)")
        if args.prompt_file:
            args.prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        if args.reps < 1:
            parser.error("--reps has to be at least 1")
    api_key = _resolve_api_key(args)
    if api_key is None and args.command not in KEYLESS_MODES:
        parser.error("no client key: pass --api-key, --key-file, or set BUNCHA_AI_API_KEY, or pass "
                     "--no-key to drive the router's anonymous tier (#208). secprobe needs none either "
                     "way — it asks for no inference (#195)")
    json_path = getattr(args, "json_out", None)
    if not args.out and not json_path:
        return _execute(args, api_key)
    console_out, console_err = sys.stdout, sys.stderr
    # Output files are opened in this sync scope (mid-run blocking open() is a no-go) and passed
    # down as open handles — the load generators only ever write + flush.
    with contextlib.ExitStack() as stack:
        out_file = stack.enter_context(open(args.out, "a", encoding="utf-8")) if args.out else None
        json_file = stack.enter_context(open(json_path, "w", encoding="utf-8")) if json_path else None
        if out_file is None:
            return _execute(args, api_key, json_file)
        # One append handle shared by stdout and stderr: checkpoints interleave cleanly on disk.
        tee_out, tee_err = _Tee(console_out, out_file), _Tee(console_err, out_file)
        sys.stdout, sys.stderr = tee_out, tee_err
        try:
            return _execute(args, api_key, json_file)
        finally:
            sys.stdout, sys.stderr = console_out, console_err
            tee_out.flush()
            tee_err.flush()


if __name__ == "__main__":
    sys.exit(main())
