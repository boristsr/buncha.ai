"""CLI for the router OpenAI-endpoint load tests (#92-#101): every request style the router serves.

Modes: list / probe / random / stress / soak / features / reasoning / realtime.
Auth + connection settings are shared by every subcommand. The base URL and client key come from CLI
flags or the ``LLM_ROUTER_BASE_URL`` / ``LLM_ROUTER_API_KEY`` environment variables; a key can also be
read from a file (``--key-file``) so it never lands in shell history.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any

from .client import DEFAULT_BASE_URL, RouterClient
from .commands import CHAT_PROMPT, cmd_list, cmd_probe, cmd_random, cmd_soak, cmd_stress
from .features import cmd_features
from .realtime import _RealtimeConnection, cmd_realtime
from .reasoning import DEFAULT_EFFORTS, DEFAULT_KNOB, REASONING_PROMPT, cmd_reasoning


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", default=os.environ.get("LLM_ROUTER_BASE_URL", DEFAULT_BASE_URL))
    common.add_argument("--api-key", default=os.environ.get("LLM_ROUTER_API_KEY"))
    common.add_argument("--key-file", help="read the client key from this file (avoids shell history)")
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

    p_stress = sub.add_parser("stress", parents=[common], help="concurrency stress across the model surface")
    p_stress.add_argument("--requests", type=int, default=200)
    p_stress.add_argument("--concurrency", type=int, default=16)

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
    p_soak.add_argument("--concurrency", type=int, default=8)
    p_soak.add_argument("--report-interval", type=float, default=30.0)
    p_soak.add_argument("--delay", type=float, default=0.0, help="per-request delay, seconds (rate limiter)")
    p_soak.add_argument(
        "--failfast-after", type=int, default=8,
        help="consecutive failures that arm the fail-fast attempt cap (default 8)",
    )
    p_soak.add_argument(
        "--failfast-timeout", type=float, default=15.0,
        help="per-attempt cap while failed-fast is armed, seconds (default 15s)",
    )
    p_soak.add_argument(
        "--cool-off", type=float, default=60.0,
        help="seconds a repeatedly-failing model is skipped from picks (0 disables)",
    )
    p_soak.add_argument(
        "--cool-off-after", type=int, default=3,
        help="consecutive failures on one model before it cools off (default 3)",
    )

    return parser


def _resolve_api_key(args: argparse.Namespace) -> str | None:
    if args.key_file:
        with open(args.key_file, encoding="utf-8") as fh:
            return fh.read().strip()
    if args.api_key:
        return args.api_key.strip()
    return None


async def _dispatch(client: RouterClient, args: argparse.Namespace) -> int:
    if args.command == "list":
        return await cmd_list(client, model_filter=args.filter)
    if args.command == "probe":
        return await cmd_probe(client, prompt=args.prompt, stream=args.stream, model_filter=args.filter)
    if args.command == "random":
        return await cmd_random(
            client, iterations=args.iterations, prompt=args.prompt, stream=args.stream,
            report_every=args.report_every, model_filter=args.filter,
        )
    if args.command == "stress":
        return await cmd_stress(
            client, requests=args.requests, concurrency=args.concurrency,
            prompt=args.prompt, stream=args.stream, model_filter=args.filter,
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
            cool_off_after=args.cool_off_after,
        )
    return 2


async def _run(args: argparse.Namespace, api_key: str) -> int:
    max_connections = max(1, getattr(args, "concurrency", 8))
    async with RouterClient(
        base_url=args.base_url, api_key=api_key, timeout=args.timeout,
        max_connections=max_connections, verify=not args.insecure,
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
        return await _dispatch(client, args)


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


def _execute(args: argparse.Namespace, api_key: str) -> int:
    try:
        return asyncio.run(_run(args, api_key))
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    api_key = _resolve_api_key(args)
    if api_key is None:
        parser.error("no client key: pass --api-key, --key-file, or set LLM_ROUTER_API_KEY")
    if not args.out:
        return _execute(args, api_key)
    console_out, console_err = sys.stdout, sys.stderr
    # One append handle shared by stdout and stderr: checkpoints interleave cleanly on disk.
    with open(args.out, "a", encoding="utf-8") as out_file:
        tee_out, tee_err = _Tee(console_out, out_file), _Tee(console_err, out_file)
        sys.stdout, sys.stderr = tee_out, tee_err
        try:
            return _execute(args, api_key)
        finally:
            sys.stdout, sys.stderr = console_out, console_err
            tee_out.flush()
            tee_err.flush()


if __name__ == "__main__":
    sys.exit(main())
