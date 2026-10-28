"""The command line for #109: list what can be rewritten, rewrite one node, apply nothing by default.

Two commands:

``list``    every rewriteable node under a path, with its location, length and how much of it is
            markup rather than prose. ``--json`` is for scripted passes (#223 works off this list).
``rewrite`` one node, or one bare string, through the model: it prints the rewrite, the deterministic
            checks, and a unified diff. It writes the file only when ``--apply`` is passed.

Auth and connection settings follow the same convention as ``scripts.loadtest``: ``--base-url``,
``--api-key``, ``--key-file``, or the ``LLM_ROUTER_BASE_URL`` / ``LLM_ROUTER_API_KEY`` environment
variables.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from .gemma import DEFAULT_MODEL, DEFAULT_TIMEOUT_S, RewriteError, complete
from .nodes import KINDS, Node, extract, find, rel_path
from .spans import check, check_plain, guard, word_count

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_UI_TARGET = Path("packages/router/src/llm_router/templates")

Completer = Callable[..., str]


def _resolve_api_key(args: argparse.Namespace) -> str | None:
    if args.key_file:
        return Path(args.key_file).read_text(encoding="utf-8").strip()
    if args.api_key:
        return args.api_key.strip()
    return None


def _cmd_list(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        print(f"no such path: {args.path}", file=sys.stderr)
        return 2
    kinds = tuple(k.strip() for k in args.kind.split(",") if k.strip())
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        print(f"unknown --kind: {', '.join(unknown)} (choose from {', '.join(KINDS)})", file=sys.stderr)
        return 2
    nodes = extract(target, REPO_ROOT, kinds)
    if args.limit:
        nodes = nodes[:args.limit]

    if args.json:
        print(json.dumps(
            [{"kind": n.kind, "path": n.path, "line": n.line, "words": n.prose_words,
              "spans": n.protected_spans, "note": n.note, "text": n.text} for n in nodes],
            indent=2,
        ))
        return 0

    print(f"{len(nodes)} nodes under {args.path}")
    for node in nodes:
        note = f" [{node.note}]" if node.note else ""
        print(f"{node.ref}  {node.kind:<5} words={node.prose_words:<3} spans={node.protected_spans}"
              f"{note}  {node.display()}")
    return 0


def _describe(node: Node) -> str:
    return f"{node.ref}  {node.kind}  {node.prose_words} words  {node.protected_spans} protected spans"


def _diff(path: str, before: str, after: str) -> str:
    lines = list(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}",
    ))
    return "".join(lines)


def _cmd_rewrite(args: argparse.Namespace, completer: Completer) -> int:
    context = args.context.strip()
    if not context:
        print("--context is required: say what the text is for and who reads it", file=sys.stderr)
        return 2

    if args.text:
        original, node = args.text, None
        source = path = None
    else:
        if not args.path or args.line is None:
            print("pass --path and --line (from `list`), or --text for a bare string", file=sys.stderr)
            return 2
        target = Path(args.path)
        if not target.is_file():
            print(f"no such file: {args.path}", file=sys.stderr)
            return 2
        source = target.read_text(encoding="utf-8")
        path = rel_path(target, REPO_ROOT)
        node = find(extract(target, REPO_ROOT), path, args.line, args.kind)
        if node is None:
            print(f"no rewriteable node at {path}:{args.line}"
                  f"{'' if args.kind is None else f' of kind {args.kind}'} — run `list` for the nodes",
                  file=sys.stderr)
            return 2
        original = node.text

    guarded = guard(original)
    if not guarded.prose.strip():
        print("this node is all markup or template expression: there is no prose to rewrite",
              file=sys.stderr)
        return 2

    if node is not None:
        print(f"node    {_describe(node)}")
    print(f"text    {' '.join(original.split())}")
    print(f"context {context}")

    if args.candidate:
        # A candidate written by hand or by the agent, markup and all: checked the same way, without
        # a model call and without a key. This is how a fix that the model could not get right —
        # a paragraph with fourteen repeated placeholders, a phrase a test quotes — still gets verified.
        candidate_file = Path(args.candidate)
        if not candidate_file.is_file():
            print(f"no such --candidate file: {args.candidate}", file=sys.stderr)
            return 2
        restored = candidate_file.read_text(encoding="utf-8").strip()
        print(f"candidate {args.candidate}")
        failures = check_plain(original, restored, max_words=args.max_words)
    else:
        print(f"model   {args.model}")
        try:
            rewrite = completer(
                guarded.prose, base_url=args.base_url, api_key=args.api_key, model=args.model,
                context=context, max_words=args.max_words, feedback=args.feedback, timeout=args.timeout,
            )
        except RewriteError as exc:
            print(f"model call failed: {exc}", file=sys.stderr)
            return 1

        failures = check(original, rewrite, max_words=args.max_words)
        if failures:
            print("\nrejected, not offered for use:", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            print("\nre-run with --feedback saying what to change, or keep the original text.",
                  file=sys.stderr)
            return 1

        try:
            restored = guarded.restore(rewrite)
        except ValueError as exc:
            print(f"rejected: protected spans: {exc}", file=sys.stderr)
            return 1

    if failures:
        print("\nrejected, not offered for use:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        if args.candidate:
            print("\nthe candidate keeps the original's names, numbers and markup; the facts are the "
                  "reader's question — read it against the code before applying.", file=sys.stderr)
        return 1

    print(f"\nrewrite ({word_count(restored)} words)")
    print(restored)

    if node is None or source is None:
        print("\nno --path: nothing to diff or apply. Verify this against the code, then put it in.")
        return 0

    updated = node.replace(source, restored)
    print()
    print(_diff(path, source, updated))
    if args.apply:
        Path(args.path).write_text(updated, encoding="utf-8")
        print(f"applied to {path}")
    else:
        print("not written: re-run with --apply once you have read this against the code")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docwriter", description="Rewrite documentation and UI text with a local Gemma (#109).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", help="every rewriteable node under a path")
    listing.add_argument("--path", default=str(DEFAULT_UI_TARGET),
                         help="file or directory (default: the admin templates)")
    listing.add_argument("--kind", default=",".join(KINDS),
                         help=f"comma-separated subset of {', '.join(KINDS)}")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.add_argument("--limit", type=int, help="show at most this many nodes")

    rewrite = sub.add_parser("rewrite", help="rewrite one node or one bare string")
    rewrite.add_argument("--path", help="file containing the node")
    rewrite.add_argument("--line", type=int, help="the node's line, as reported by `list`")
    rewrite.add_argument("--kind", choices=KINDS, help="when several nodes share a line")
    rewrite.add_argument("--text", help="rewrite this string instead of a node from a file")
    rewrite.add_argument("--context", required=True,
                         help="what the text is for: page or feature, who reads it, what must not change")
    rewrite.add_argument("--max-words", type=int, help="length limit enforced before the rewrite is shown")
    rewrite.add_argument("--feedback", help="why the last attempt was rejected, sent to the model")
    rewrite.add_argument("--candidate", help="verify this file's text instead of asking the model")
    rewrite.add_argument("--apply", action="store_true", help="write the file; without it nothing changes")
    rewrite.add_argument("--model", default=os.environ.get("LLM_ROUTER_DOCWRITER_MODEL", DEFAULT_MODEL))
    rewrite.add_argument("--base-url", default=os.environ.get("LLM_ROUTER_BASE_URL", "http://127.0.0.1:8000"))
    rewrite.add_argument("--api-key", default=os.environ.get("LLM_ROUTER_API_KEY"))
    rewrite.add_argument("--key-file", help="read the client key from this file (avoids shell history)")
    rewrite.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    return parser


def main(argv: list[str] | None = None, completer: Completer | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list":
        return _cmd_list(args)
    if args.candidate:
        # A hand-written candidate is checked without a model, so it needs no key.
        return _cmd_rewrite(args, completer or complete)
    args.api_key = _resolve_api_key(args)
    if args.api_key is None:
        parser.error("no client key: pass --api-key, --key-file, or set LLM_ROUTER_API_KEY")
    return _cmd_rewrite(args, completer or complete)
