"""The command line for #109: list what can be rewritten, rewrite a block, apply nothing by default.

Four commands:

``list``    every rewriteable node under a path, with its location, length and how much of it is
            markup rather than prose. ``--json`` is for scripted passes (#223 works off this list).
``scan``    every interface string in the repo — templates, docs and the settings catalog — with its
            review state from the marker beside it (#457), whether anything explains it (#460) and
            whether a test quotes it verbatim (#458). No model call, so no key.
``note``    what one string is *for*, filed beside it in that file's comment syntax: the page it is on,
            what it actually controls, whether a restart is needed. `rewrite` then sends it to the model
            by itself, so the explanation an agent worked out from the code is typed once (#460).
``rewrite`` one piece of text through the model — a template node, a bare string, text on stdin, a
            block lifted into a file, a section of a document, or a whole document — with the surrounding
            context attached. It prints the rewrite, the deterministic checks, and a unified diff. It
            writes a file only when ``--apply`` (or ``--out``) is passed.

The unit of work is whatever block the agent judged worth rewriting, not whatever a regex can isolate.
A tooltip is one call; a settings-page field description is one call; a section of `docs/api.md` is one
call; a release note from anywhere is one call. The checks are the same in every mode: markup that is not
prose comes back unchanged, names and numbers survive, the layout holds, and nothing is written before it
is read. Which *markup* rules apply is what ``--guard`` is for, and ``auto`` reads the text: markdown
structure first, then template markup, then no markup contract at all.

A write leaves a claim behind. ``--apply`` needs ``--ticket`` and writes ``copy ok <fp> #<ticket>`` above
the string it changed, in that file's comment syntax; ``--keep`` writes the same claim for a string that
was read and judged already right, with no model call and no text change. ``rewrite`` then refuses a
string whose fingerprint still matches the marker beside it, which is what stops a second pass from
re-rewriting prose somebody already reviewed (#457, #458). The fingerprint covers the note filed beside the
string as well as the sentence, because the note is part of what the reviewer read: change the explanation
and the string reopens as ``drift`` (#460).

Auth and connection settings follow the same convention as ``scripts.loadtest``: ``--base-url``,
``--api-key``, ``--key-file``, or ``DOCWRITER_BASE_URL`` / ``DOCWRITER_API_KEY`` / ``DOCWRITER_MODEL``
(``BUNCHA_AI_*`` equivalents are read too). The default endpoint is the maintainer's Gemma 4 router, not
this checkout's: the copy pass runs while the instance under test is being restarted.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .catalog import catalog_strings
from .documents import (
    check_document,
    check_document_plain,
    find_section,
    guard_document,
    headings,
    looks_like_markdown,
)
from .gemma import (
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_S,
    DOCUMENT_MAX_TOKENS,
    RewriteError,
    api_origin,
    complete,
    configured_base_url,
    missing_base_url_message,
    resolve_model,
)
from .nodes import KINDS, Node, extract, find, prose_counts, rel_path
from .scan import ALL_KINDS, CATALOG_PATH, EXPLAINED, all_rows, quote_index, quoted_by
from .scan import render as render_rows
from .spans import MARKUP_CHARS, check, check_plain, guard, word_count
from .state import (
    STATES,
    Marker,
    classify,
    insert_marker,
    insert_note,
    marker_above,
    note_above,
    reviewed,
    unit_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_UI_TARGET = Path("packages/router/src/buncha_ai/templates")

Completer = Callable[..., str]


def _setting(*names: str) -> str | None:
    """The first of these environment variables that is set — ``DOCWRITER_*`` ahead of ``BUNCHA_AI_*``.

    The tool talks to whatever router the caller names, which is usually not the instance this checkout
    builds, so ``DOCWRITER_*`` is the name that describes the tool and comes first; ``BUNCHA_AI_*`` is
    still read so an existing shell setup keeps working unchanged.
    """
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def _resolve_api_key(args: argparse.Namespace) -> str | None:
    """The client key, from the flag, the key file, or the environment — in that order.

    `--key-file` and `DOCWRITER_KEY_FILE` exist so a real key stays out of shell history and out of a
    command line that other users can read with `pgrep -fa`; the tool's own key for the maintainer's
    router belongs in `secure_content/`, which git ignores.
    """
    key_file = args.key_file or _setting("DOCWRITER_KEY_FILE")
    if key_file:
        return Path(key_file).read_text(encoding="utf-8").strip()
    if args.api_key:
        return args.api_key.strip()
    return None


GUARDS = ("auto", "ui", "markdown", "plain")


@dataclass
class Target:
    """What is being rewritten, how it is protected, and where the answer would be written back to.

    ``guard`` selects the protection and the checks: ``markdown`` lifts fences, tables, links and inline
    code and verifies the heading spine; ``ui`` lifts Jinja expressions and markup and refuses any
    character that would break an attribute; ``plain`` lifts what markup it finds but refuses no markup
    character, because arbitrary text is not going back into a template. ``mode`` is ``node`` for one
    template string — the only case that uses the short prompt — and ``block`` for everything the agent
    hands over as a whole piece. ``section`` is the line range of a selected section inside ``source``;
    ``None`` means the whole file.
    """

    original: str
    mode: str = "block"
    guard: str = "ui"
    source: str | None = None
    path: str | None = None
    node: Node | None = None
    section: tuple[int, int] | None = None
    out: str | None = None
    # #460: what the file already says about this string. `review_note` is the explanation someone wrote
    # beside it with `note`; `inherited` is what the module states about the key without anyone typing it —
    # which card the setting renders on and what that card is for, or that no control changes it. Both are
    # sent to the model as context, which is what turns "the agent must re-derive the facts every run" into
    # a lookup. A whole document or section has neither: there is no one string to have annotated.
    review_note: str = ""
    inherited: tuple[str, ...] = ()

    @property
    def block(self) -> bool:
        return self.mode != "node"

    @property
    def allow_markup(self) -> bool:
        """Whether the rewrite may use markup characters the original did not."""
        return self.guard == "plain"

    def described(self) -> str:
        if self.node is not None:
            note = f" {self.node.note}" if self.node.note else ""
            return (f"{self.node.ref}  {self.node.kind}{note}  {self.node.prose_words} words  "
                    f"{self.node.protected_spans} protected spans")
        where = f"  {self.path}" if self.path else ""
        if self.section is not None:
            start, end = self.section
            return f"section {start + 1}-{end}{where}  {word_count(self.original)} words  {self.guard}"
        return f"{self.mode}{where}  {word_count(self.original)} words  {self.guard} guard"

    def splice(self, restored: str) -> str:
        """The whole file with this block replaced, keeping the parts the tool never touched."""
        assert self.source is not None
        if self.node is not None:
            # A node is a slice of a template, not the template. Swapping the whole file for the node's
            # own text would delete every macro, tag and attribute around it — the tool's `--apply` is
            # allowed to change one string and nothing else, so the slice replacement is what writes back.
            # `Node.replace` keeps the surrounding bytes and re-wraps the new text at the repo's width,
            # preserving the node's original indent.
            return self.node.replace(self.source, restored)
        if self.section is None:
            ending = "\n" if self.source.endswith("\n") else ""
            return restored.rstrip("\n") + ending
        lines = self.source.splitlines(keepends=True)
        start, end = self.section
        return "".join(lines[:start]) + restored.rstrip("\n") + "\n" + "".join(lines[end:])


def _pick_guard(text: str, requested: str) -> str:
    """Which protection applies — unless the caller said.

    Three contracts, from tightest to loosest: a markdown block protects its fences, tables, links and
    heading spine; a template string protects its Jinja and markup and refuses any character that would
    break an attribute; **plain** text — a release note, a changelog line, a paragraph of notes — has no
    markup contract at all, so it is held to names, numbers and length only. Auto-detection reads the text:
    markdown structure wins, then any markup character, then plain. ``--guard`` overrides it, which is also
    how a caller says "this string is going back into a ``title="…"`` attribute" about text that looks like
    plain prose.
    """
    if requested != "auto":
        return requested
    if looks_like_markdown(text):
        return "markdown"
    try:
        carries_markup = bool(guard(text).spans) or any(char in text for char in MARKUP_CHARS)
    except ValueError:
        # A text holding its own [[Pn]] marker is the guard's problem to report, not a reason to guess.
        carries_markup = True
    return "ui" if carries_markup else "plain"


def _kinds(raw: str, allowed: tuple[str, ...]) -> tuple[str, ...] | None:
    """`--kind` parsed, with a message that names the choices when a word is not one of them."""
    kinds = tuple(part.strip() for part in raw.split(",") if part.strip())
    unknown = [kind for kind in kinds if kind not in allowed]
    if unknown:
        print(f"unknown --kind: {', '.join(unknown)} (choose from {', '.join(allowed)})", file=sys.stderr)
        return None
    return kinds


def _cmd_list(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        print(f"no such path: {args.path}", file=sys.stderr)
        return 2
    kinds = _kinds(args.kind, KINDS)
    if kinds is None:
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


def _cmd_scan(args: argparse.Namespace) -> int:
    """Report every interface string with its review state. No model call, so it needs no key (#458)."""
    kinds = _kinds(args.kind, ALL_KINDS)
    if kinds is None:
        return 2
    sources = [Path(args.path)] if args.path else None
    if sources and not sources[0].exists():
        print(f"no such path: {args.path}", file=sys.stderr)
        return 2
    # The quote index is this repo's tests, so it is only worth building for a path inside the repo: a
    # file elsewhere cannot be quoted by them, and a scan of a scratch file should not spend a second
    # parsing the suite for flags that cannot mean anything.
    wants_quotes = True if args.path is None else _in_repo(args.path)
    rows = all_rows(REPO_ROOT, sources=sources, kinds=kinds, use_quotes=wants_quotes)
    if args.state:
        rows = [row for row in rows if row.state == args.state]
    if args.explained:
        # The work list #460 is aiming at: `--explained none` is every string a rewrite would have to
        # guess at, which is the count a pass drives to zero before it starts rewriting anything.
        rows = [row for row in rows if row.explained == args.explained]
    if args.limit:
        rows = rows[:args.limit]
    print(render_rows(rows, as_json=args.json))
    return 0


def _in_repo(path: str) -> bool:
    """Whether this path is inside the repo whose tests and generated docs the tool knows about.

    `rel_path` prints repo-relative paths for files inside the repo and absolute paths for anything else
    (a scratch fixture lives elsewhere), so a relative name is read as repo-relative here too.
    """
    if not path:
        return False
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    try:
        candidate.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return True


def _diff(path: str, before: str, after: str) -> str:
    lines = list(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}",
    ))
    return "".join(lines)


def _shown(text: str, limit: int) -> str:
    """One collapsed line, with an ellipsis when it was cut.

    Every report line here is a preview of something longer, and a preview that ends mid-sentence reads
    like an ending. `scan` already marks its cuts this way.
    """
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _load_node(args: argparse.Namespace) -> Target | None:
    """One string in one file, selected the way `list` or `scan` reported it.

    Shared by `rewrite` and `note` because both need the same selection rules, and a note that lands on the
    wrong string is worse than no note: it explains a neighbouring entry to everyone who reads the file, and
    the marker beside it then claims to have reviewed the pair.
    """
    if not args.path or (args.line is None and args.key is None):
        print("select one string: --path with --line, or --key in the settings catalog", file=sys.stderr)
        return None
    target = Path(args.path)
    if not target.is_file():
        print(f"no such file: {args.path}", file=sys.stderr)
        return None
    source = target.read_text(encoding="utf-8")
    path = rel_path(target, REPO_ROOT)

    if target.suffix == ".py":
        # The settings catalog is a Python file, and its copy is dict *values*: `scan` reports them, and
        # the same line or key selects one here. A key matters because it survives what #457's marker
        # write does to the file — inserting a marker line moves every line number below it, so a work
        # list taken before an apply can point at a neighbour of the string it named.
        candidates = catalog_strings(target, REPO_ROOT)
        if args.line is not None:
            node = find(candidates, path, args.line, args.kind)
        else:
            named = [item for item in candidates if item.key == args.key]
            if args.kind is None and len(named) > 1:
                # A key is not a unique name in this catalog: `queue_global_depth` has a label on one
                # line and its tooltip on another, and both are copy. Guessing which one the caller meant
                # is how a rewrite replaces a field's name when someone wanted its sentence.
                print(f"--key {args.key} names {len(named)} strings in {path}. Say which one with "
                      f"--kind:", file=sys.stderr)
                for item in named:
                    print(f"  {item.line}  {item.kind}  {item.constant}", file=sys.stderr)
                return None
            node = next((item for item in named if args.kind is None or item.kind == args.kind), None)
        if node is None:
            print(f"no rewriteable string in {path} at "
                  f"{args.line if args.line is not None else f'key {args.key}'}"
                  f"{'' if args.kind is None else f' of kind {args.kind}'} — run `scan --path {args.path}` "
                  f"for the strings, their lines and their keys", file=sys.stderr)
            return None
    else:
        node = find(extract(target, REPO_ROOT), path, args.line, args.kind)
        if node is None:
            print(f"no rewriteable string at {path}:{args.line}"
                  f"{'' if args.kind is None else f' of kind {args.kind}'} — run `scan --path {args.path}` "
                  f"for the strings and their lines", file=sys.stderr)
            return None
    if not getattr(node, "rewritable", True):
        print(f"{node.ref}: could not locate this string in the file to rewrite it safely. Edit it by "
              f"hand, or report it on #458.", file=sys.stderr)
        return None
    if target.suffix == ".py" and getattr(node, "start", -1) >= 0 \
            and source[node.start:node.start + 3] in ('"""', "'''"):
        # A comment cannot be put above a string that opens with a triple quote: the line before its end
        # is still inside it. Every value in this catalog is written as quoted literals for that reason, so
        # the refusal is a guard, not a limitation someone has to discover by corrupting a module.
        print(f"{node.ref}: this string is written as a multi-line string literal, so a comment above it "
              f"would land inside it. Edit it by hand.", file=sys.stderr)
        return None
    lines = source.splitlines()
    return Target(original=node.text, mode="node", guard="ui", source=source, path=path, node=node,
                  review_note=note_above(lines, node.line), inherited=tuple(getattr(node, "inherited", ())))


def _load_target(args: argparse.Namespace) -> Target | None:
    """Resolve the four input shapes into one Target, or print why the selection was unusable."""
    if args.document:
        target = Path(args.document)
        if not target.is_file():
            print(f"no such file: {args.document}", file=sys.stderr)
            return None
        source = target.read_text(encoding="utf-8")
        path = rel_path(target, REPO_ROOT)
        if args.heading:
            section = find_section(source, args.heading)
            if section is None:
                print(f"no heading matching {args.heading!r} in {path}. Headlines are:", file=sys.stderr)
                for _, _, title in headings(source):
                    print(f"  {title}", file=sys.stderr)
                return None
            start, end, _, _ = section
            lines = source.splitlines(keepends=True)
            original = "".join(lines[start:end])
            return Target(original=original, mode="block", guard=_pick_guard(original, args.guard),
                          source=source, path=path, section=(start, end))
        return Target(original=source, mode="block", guard=_pick_guard(source, args.guard),
                      source=source, path=path)

    if args.heading:
        print("--heading selects a section of --document", file=sys.stderr)
        return None

    if args.text_file:
        if args.text_file == "-":
            original = sys.stdin.read()
            return Target(original=original, mode="block", guard=_pick_guard(original, args.guard),
                          path="<stdin>", out=args.out)
        target = Path(args.text_file)
        if not target.is_file():
            print(f"no such --text-file: {args.text_file}", file=sys.stderr)
            return None
        original = target.read_text(encoding="utf-8")
        return Target(original=original, mode="block", guard=_pick_guard(original, args.guard),
                      path=str(target), out=args.out)

    if args.text == "-":
        original = sys.stdin.read()
        return Target(original=original, mode="text", guard=_pick_guard(original, args.guard),
                      out=args.out)

    if args.text:
        return Target(original=args.text, mode="text", guard=_pick_guard(args.text, args.guard),
                      out=args.out)

    if not args.path or (args.line is None and args.key is None):
        print("pass --document, --text-file, --text, or --path and --line / --key (from `scan`)",
              file=sys.stderr)
        return None
    return _load_node(args)


def _file_context(target: Target) -> str:
    """What the file already says about this string, as context for the model (#460).

    The written note first, because it is the explanation somebody worked out from the code; then the facts
    the module states about the key, which nobody had to write at all. Both are *about* the string rather
    than instructions for the rewrite, so they are labelled as what they are: a model told "this key belongs
    to the Routing card" will keep the sentence in that card's vocabulary, and a model told nothing will
    invent a context and write the tooltip for a different page.
    """
    parts: list[str] = []
    if target.review_note:
        parts.append("Filed beside this string:\n" + target.review_note)
    if target.inherited:
        parts.append("Stated by the module that holds this string:\n" + "\n".join(target.inherited))
    return "\n\n".join(parts)


def _context_of(args: argparse.Namespace, target: Target) -> tuple[str, tuple[str, ...], str | None]:
    """The context to send, where each part of it came from, and the reason the selection was unusable.

    Returns ``(context, sources, problem)``. A missing context document used to come back as an empty
    string, which surfaced as "--context is required" — an error message pointing at the one flag the
    caller had definitely passed. The sources are printed, because a rewrite that ran on a note filed last
    year should not read like a rewrite someone briefed, and `#460`'s saving is invisible otherwise.
    """
    context = (args.context or "").strip()
    sources: list[str] = ["typed"] if context or args.context_file else []
    if args.context_file:
        document = Path(args.context_file)
        if not document.is_file():
            return "", (), f"no such --context-file: {args.context_file}"
        context += f"\n\nContext document ({document}):\n" + document.read_text(encoding="utf-8").strip()
    filed = _file_context(target)
    if filed:
        context = f"{context}\n\n{filed}".strip() if context else filed
        if target.review_note:
            sources.append("note")
        if target.inherited:
            sources.append("catalog")
    return context, tuple(sources), None


def _cmd_rewrite(args: argparse.Namespace, completer: Completer) -> int:
    if args.raw and args.apply:
        # `--raw` reserves stdout for the text, which is the one thing `--apply` cannot do: the write is
        # gated on the unified diff, and a rewrite applied without anyone reading what it replaced is how
        # #109's `--apply` bug wrote a paragraph back as a whole template while exiting 0.
        print("--raw and --apply do not go together: --raw prints only the text, and --apply writes a "
              "file that has to be read as a diff first", file=sys.stderr)
        return 2

    target = _load_target(args)
    if target is None:
        return 2

    span = _generated_span(target.source) if target.source else None
    if span and _inside_generated(target, span[0], span[1]):
        _refuse_generated(target, span)
        return 2

    if target.node is not None and args.ticket is None:
        # #457's whole point is that a review names the ticket it belongs to, and the marker is asked for
        # on a *preview* too so the diff being read is the diff that gets written: a caller who approves
        # seven changed lines and then finds an eighth, a comment line they were never shown, has not
        # reviewed the change. A whole document or section is exempt because there is no one string to
        # mark, and a flag that asks for a ticket the tool would not record is how a flag starts looking
        # like ceremony.
        print("one string in one file is reviewed against a ticket: pass --ticket <n>. The marker it "
              "writes is part of the diff below, so what is shown is what would be written (#457). A "
              "whole document needs no ticket: there is no one string beside which to mark it.",
              file=sys.stderr)
        return 2

    if target.node is not None and target.source is not None and not args.force:
        # The rule that makes #458's `scan` state mean anything: reviewed prose is not offered to a model
        # again. Without it, every pass over a page rewrites text somebody already read and judged, and
        # the fingerprint is what proves the marker is about *this* text and not its neighbour's.
        marker = marker_above(target.source.splitlines(), target.node.line)
        if reviewed(target.node.text, marker, target.review_note):
            print(f"{target.node.ref} was already reviewed: {marker.verdict}, in "
                  f"#{marker.ticket if marker.ticket else 'a marker with no ticket number'}. `scan` "
                  f"reports it as {marker.verdict}; pass --force to take it up again.", file=sys.stderr)
            return 2

    if args.keep:
        return _cmd_keep(target, args)

    context, sources, problem = _context_of(args, target)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if not context:
        # #460's other half: the explanation does not have to be retyped every run. When nothing is filed
        # beside the string and the caller typed nothing, the model would be guessing at what the copy is
        # for — which is the failure this flag exists to prevent.
        print("--context is required: say what the text is for and who reads it, or file that answer beside "
              "the string once with `note` and it is used from then on (#460)", file=sys.stderr)
        return 2

    def say(*line: object) -> None:
        """Report a step, except under `--raw`, where stdout belongs to the text alone.

        The report is not dropped, only moved: which model answered and which guard was picked are the
        two facts a reviewer needs to tell whether the prose is worth reading at all, and under `--raw`
        they still have to arrive somewhere other than the pipe.
        """
        print(*line, file=sys.stderr if args.raw else sys.stdout)

    guard_fn = guard_document if target.guard == "markdown" else guard
    try:
        guarded = guard_fn(target.original)
    except ValueError as exc:
        print(f"cannot guard this text: {exc}", file=sys.stderr)
        return 2
    if not guarded.prose.strip():
        print("this text is all markup or template expression: there is no prose to rewrite",
              file=sys.stderr)
        return 2

    say(f"block   {target.described()}")
    if target.guard == "markdown":
        say(f"layout  {len(guarded.spans)} protected blocks · "
            f"{len(guarded.prose.split())} words of prose reach the model "
            "(code, tables, links and inline code are held aside)")
    elif target.guard == "plain":
        say("layout  no markup contract: names, numbers and length are checked, markup characters are "
            "not. Pass --guard ui if this text goes back into a template attribute")
    say(f"text    {_shown(target.original, 400)}")
    say(f"context {_shown(context, 320)}")
    if sources != ("typed",):
        # #460's saving, said out loud: this rewrite was briefed by what is already in the file, not by
        # someone typing what the string means for the hundred-and-thirty-eighth time.
        label = {"typed": "typed on the command line", "note": "note filed beside it",
                 "catalog": "stated by the module that holds it"}
        say(f"        briefed by: {' + '.join(label[source] for source in sources)}")

    if args.candidate:
        # A candidate written by the agent, markup and all: checked the same way, without a model call
        # and without a key. This is how a block the model could not get right — fourteen repeated
        # placeholders, a phrase a test quotes — still gets verified before it is put in.
        candidate_file = Path(args.candidate)
        if not candidate_file.is_file():
            print(f"no such --candidate file: {args.candidate}", file=sys.stderr)
            return 2
        restored = candidate_file.read_text(encoding="utf-8")
        say(f"candidate {args.candidate}")
        if target.guard == "markdown":
            failures = check_document_plain(target.original, restored, max_words=args.max_words)
        else:
            failures = check_plain(target.original, restored, max_words=args.max_words,
                                   allow_markup=target.allow_markup)
    else:
        model = args.model
        if model == DEFAULT_MODEL and completer is complete:
            # `auto` is the endpoint's choice, so ask it *before* the completion and print what it said:
            # the 26B and the 31B are different rewrites, and the reviewer and the ticket comment need to
            # know which one wrote the text. `complete` sees an explicit id now and does not ask twice.
            try:
                model = resolve_model(args.base_url, args.api_key, model, args.timeout)
            except RewriteError as exc:
                print(f"model call failed: {exc}", file=sys.stderr)
                return 1
        say(f"model   {model} at {api_origin(args.base_url)}")
        try:
            rewrite = completer(
                guarded.prose, base_url=args.base_url, api_key=args.api_key, model=model,
                context=context, max_words=args.max_words, feedback=args.feedback, timeout=args.timeout,
                max_tokens=args.max_tokens, block=target.block,
            )
        except RewriteError as exc:
            print(f"model call failed: {exc}", file=sys.stderr)
            return 1

        if target.guard == "markdown":
            failures = check_document(target.original, rewrite, max_words=args.max_words)
        else:
            failures = check(target.original, rewrite, max_words=args.max_words,
                             allow_markup=target.allow_markup)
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

    if args.raw:
        # Text out, and stdout holds nothing else. The checks above ran over this same text and returned
        # 1 before reaching here if any of them failed, so `--raw` cannot hand back unverified prose — it
        # only decides whether the caller has to cut the report out of the answer.
        if target.out:
            Path(target.out).write_text(restored, encoding="utf-8")
            say(f"written to {target.out}")
        sys.stdout.write(restored.rstrip("\n") + "\n")
        return 0

    print(f"\nrewrite ({word_count(restored)} words)")
    print(restored.rstrip("\n"))

    if target.out:
        Path(target.out).write_text(restored, encoding="utf-8")
        print(f"\nwritten to {target.out}")
        return 0

    if target.source is None:
        print("\nno file behind this text: nothing to diff or apply. Verify it against the code, "
              "then put it in.")
        return 0

    try:
        updated = target.splice(restored)
    except ValueError as exc:
        # A catalog entry that does not read back as written is a refusal, not a warning: `ast` chose both
        # the text and the offsets, so a disagreement means the tool misunderstood the file.
        print(f"refused, not written: {exc}", file=sys.stderr)
        return 1

    marked, marker_note = _review_marker(target, args, updated, verdict="ok", text=restored)
    print()
    print(_diff(target.path or target.original[:12], target.source, marked))
    return _write(target, args, marked, marker_note)


def _cmd_keep(target: Target, args: argparse.Namespace) -> int:
    """Record "read, and deliberately left alone" beside one string, with no model call (#457).

    The verdict that otherwise leaves no trace at all. An agent that reads a tooltip, checks it against the
    code, and decides the wording is already right has done the work — and the next pass over that page
    would pay for it again, because nothing in the file says anybody looked. `--keep` writes the marker and
    changes no text, which is what turns that reading into the `keep` state `scan` counts.
    """
    if target.node is None or target.source is None:
        print("--keep marks one string in a file: select it with --path and --line, or --key",
              file=sys.stderr)
        return 2
    marked, marker_note = _review_marker(target, args, target.source, verdict="keep", text=target.node.text)
    print(f"keep    {target.described()}")
    print(f"text    {_shown(target.node.text, 400)}")
    if _diff(target.path, target.source, marked) == "":
        print("nothing to write: the marker is already there")
        return 0
    print()
    print(_diff(target.path, target.source, marked))
    return _write(target, args, marked, marker_note)


def _cmd_note(args: argparse.Namespace) -> int:
    """File, update or remove the explanation beside one string (#460).

    The explanation is the thing an agent spends the most time on and the thing it least often writes
    down: which page this tooltip is on, what the setting actually controls, whether a restart is needed.
    Working it out once and putting it in the file, in the file's own comment syntax, means the next
    rewrite of that string is briefed instead of guessing — `rewrite` sends what is filed there to the
    model by itself — and a human reviewing the diff sees the claim about the string next to the change to
    it.

    No model is involved, so this works with no key, on a machine with no endpoint.
    """
    target = _load_node(args)
    if target is None:
        return 2
    node = target.node
    span = _generated_span(target.source)
    if span and _inside_generated(target, span[0], span[1]):
        _refuse_generated(target, span)
        return 2

    before = marker_above(target.source.splitlines(), node.line)
    _, _, all_markup = prose_counts(node.text)
    state = classify(node.text, before, all_markup, target.review_note)

    if not args.text and not args.remove:
        # `note` with no payload is a lookup: the state of a string, and whether anything explains it.
        # A pass that has to re-read the file to find that out is a pass that will skip the question.
        print(f"string  {target.described()}")
        print(f"text    {_shown(node.text, 400)}")
        print(f"state   {state}{f' in #{before.ticket}' if before and before.ticket else ''}")
        print(f"filed   {_shown(target.review_note, 400) or '(nothing — a rewrite here is guessing)'}")
        for line in target.inherited:
            print(f"stated  {_shown(line, 400)}")
        return 0

    note = "" if args.remove else (sys.stdin.read() if args.text == "-" else args.text)
    try:
        updated = insert_note(target.source, node.line, note, Path(args.path).suffix)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    filed = note_above(updated.splitlines(), node.line)
    after = classify(node.text, before, all_markup, filed)
    print(f"string  {target.described()}")
    print(f"text    {_shown(node.text, 400)}")
    print(f"state   {state} → {after}")
    if after == "drift" and state in ("ok", "keep"):
        # The consequence of #460's rule, said out loud: the verdict was about the explanation that used to
        # be there, so changing the explanation reopens the string. Nothing fixes that except reading it
        # again — which is the point.
        print(f"        the {state} claim in "
              f"#{before.ticket if before and before.ticket else 'a marker with no ticket number'} is now "
              f"about a different explanation. Read the string again and `--keep` it, or rewrite it.")
    if updated == target.source:
        print("nothing to write: the note already says this")
        return 0
    print()
    print(_diff(target.path, target.source, updated))
    return _write(target, args, updated, "note removed" if args.remove else "note filed",
                  wording_moves=False)


def _review_marker(target: Target, args: argparse.Namespace, updated: str, verdict: str,
                   text: str) -> tuple[str, str]:
    """``updated`` with the review marker above the string, plus one line saying what happened.

    The marker is written into the content the diff prints, so nobody reads and approves a text change and
    then finds a comment line they were never shown. It goes *above* the string because that is where
    :func:`scripts.docwriter.state.marker_above` reads it back, and a line copied from the string's own
    indent is what keeps it inside the dict entry, tag or paragraph it belongs to.

    The fingerprint is of the text about to be stored, not of the text that was there: the claim is about
    what a reader reviewed, and #457 makes a later hand edit reopen the string by comparing against it.
    """
    node = target.node
    if node is None:
        return updated, ("no marker: this wrote a whole file or section, so there is no one string to "
                         "mark. Select one with --path and --line to record a review (#457)")
    if args.ticket is None:
        return updated, "no marker yet: pass --ticket <n> and it is written with the change"
    # The claim hashes the note that will sit beside the string, not just the sentence: #460 makes the
    # explanation part of what was reviewed, and a fingerprint taken without it would leave the string
    # reading as `drift` the moment `scan` recomputed it with the note included.
    note = note_above(updated.splitlines(), node.line)
    try:
        marked = insert_marker(updated, node.line,
                               Marker(verdict=verdict, fingerprint=unit_fingerprint(text, note),
                                      ticket=args.ticket),
                               Path(args.path).suffix)
    except ValueError as exc:
        return updated, f"no marker written: {exc}"
    return marked, f"marked {verdict} in #{args.ticket}"


def _write(target: Target, args: argparse.Namespace, content: str, marker_note: str,
           wording_moves: bool = True) -> int:
    """Write when told to, and say either way what the marker did.

    ``wording_moves`` is false for a write that adds a comment and changes no copy — `note`. The two
    warnings this prints exist because a *sentence* changed: one for the test asserting on it, one for the
    document generated from it. Firing them at a write that cannot move a sentence teaches the reader to
    ignore the warnings that matter.
    """
    if wording_moves:
        _warn_quoted(target, args)
        _warn_generated(target, args)
    if args.apply:
        # `note` has no --document: it only ever writes the file holding the one string it annotated.
        given = getattr(args, "document", None) or args.path
        destination = Path(given)
        destination.write_text(content, encoding="utf-8")
        print(f"applied to {target.path} · {marker_note}")
        return 0
    print(f"not written: re-run with --apply once you have read this against the code ({marker_note})")
    return 0


def _warn_quoted(target: Target, args: argparse.Namespace) -> None:
    """Warn when the wording being replaced is load-bearing in a test (#458).

    Page tests assert on exact phrases, so the better sentence can pass every check and still break the
    suite on the same commit. `scan` prints this on the row; the point of printing it here is that the
    moment it matters is the write, not the reading, and the index is only built for a write — a preview
    stays fast.
    """
    if target.node is None or not args.apply or not _in_repo(target.path):
        return
    flagged = quoted_by(target.node.text, quote_index(REPO_ROOT))
    if flagged:
        print(f"warning: {', '.join(flagged)} asserts on this wording. Update that test in the same "
              f"commit, or the suite fails on a sentence that is merely better written.", file=sys.stderr)


# Files whose wording another file is generated from. A copy tool that rewrites one of these without
# saying so leaves a document that no longer matches the surface it describes, and the test for that
# mismatch reads as a mystery until someone realises which side moved.
_GENERATED_FROM = {"packages/router/src/buncha_ai/settings_catalog.py":
                   ("docs/settings.md", "test_settings_reference.py")}

# The block markers a generator writes around its own output, so the tool can find the generated half of a
# file without importing the generator. `docs/settings.md` carries one, and `test_settings_reference.py`
# compares the file against what `settings_catalog.render_reference()` produces right now — so a sentence
# improved on the page side is a failing test on the same commit, and a divergence rather than a fix.
_GENERATED_START_RE = re.compile(r"<!--\s*generated by (?P<source>[^\n]+?):")
_GENERATED_END_RE = re.compile(r"<!--\s*end of the generated")


def _generated_span(source: str) -> tuple[int, int, str] | None:
    """``(start_line, end_line, generator)`` of a generated block, 1-based and inclusive."""
    lines = source.splitlines()
    start = source_name = None
    for index, line in enumerate(lines, 1):
        found = _GENERATED_START_RE.search(line)
        if found:
            start, source_name = index, found.group("source").strip()
            break
    if start is None:
        return None
    for index in range(start, len(lines) + 1):
        if _GENERATED_END_RE.search(lines[index - 1]):
            return start, index, source_name
    return start, len(lines), source_name


def _inside_generated(target: Target, start: int, end: int) -> bool:
    """Whether the selection the tool is about to write overlaps the file's generated block."""
    if target.section is not None:
        sel_start, sel_end = target.section[0] + 1, target.section[1]
    elif target.node is not None:
        sel_start = sel_end = target.node.line
    else:
        sel_start, sel_end = 1, len(target.source.splitlines()) if target.source else 0
    return sel_start <= end and sel_end >= start


def _refuse_generated(target: Target, span: tuple[int, int, str]) -> None:
    start, end, generator = span
    print(f"refused: lines {start}-{end} of {target.path} are generated by {generator}. Rewrite the "
          f"string in the source the generator reads instead — `scan --path {CATALOG_PATH}` lists them "
          f"with their lines and keys.", file=sys.stderr)


def _warn_generated(target: Target, args: argparse.Namespace) -> None:
    if not args.apply:
        return
    generated = _GENERATED_FROM.get(target.path)
    if generated:
        document, guard = generated
        print(f"reminder: {document}'s tables are generated from {target.path}. Re-render them in the "
              f"same commit — {guard} compares the file against what the generator produces.",
              file=sys.stderr)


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

    scanning = sub.add_parser("scan", help="every interface string, with the state of its review, what "
                                           "explains it, and whether a test quotes it (no model call, no "
                                           "key)")
    scanning.add_argument("--path", help="file or directory (default: the admin templates, docs/, "
                                         "README.md and settings_catalog.py)")
    scanning.add_argument("--kind", default=",".join(ALL_KINDS),
                         help=f"comma-separated subset of {', '.join(ALL_KINDS)} — label, help and group "
                              "are the settings catalog; title, intro and hint are the templates")
    scanning.add_argument("--state", choices=STATES, help="report only this state (todo, ok, keep, "
                                                          "drift, markup)")
    scanning.add_argument("--explained", choices=EXPLAINED, help="report only strings with a written note, "
                                                                 "with an inherited one, or with neither — "
                                                                 "`--explained none` is the list of strings "
                                                                 "a rewrite would be guessing at (#460)")
    scanning.add_argument("--json", action="store_true", help="machine-readable output")
    scanning.add_argument("--limit", type=int, help="show at most this many strings")

    rewrite = sub.add_parser("rewrite", help="rewrite one block of text: a node, a string, a file, "
                                            "a section, or a whole document")
    rewrite.add_argument("--document", help="rewrite this markdown file (or one section with --heading)")
    rewrite.add_argument("--heading", help="within --document, the section whose heading contains this text")
    rewrite.add_argument("--text-file", help="rewrite the block in this file, or on stdin with -; "
                                             "write the answer with --out")
    rewrite.add_argument("--out", help="where the rewrite goes, for --text and --text-file")
    rewrite.add_argument("--path", help="file holding the string: a template, a markdown document, or "
                                        "the settings catalog module")
    rewrite.add_argument("--line", type=int, help="the string's line, as reported by `list` or `scan`")
    rewrite.add_argument("--key", help="in a settings catalog constant, the settings key the string "
                                       "belongs to: it survives a marker being written, a line number "
                                       "does not")
    rewrite.add_argument("--kind", choices=ALL_KINDS, help="when several strings share a line")
    rewrite.add_argument("--text", help="rewrite this string instead of a block from a file, or on stdin "
                                        "with -")
    rewrite.add_argument("--guard", choices=GUARDS, default="auto",
                         help="protection to use: markdown (fences, tables, links, headings), ui (Jinja "
                              "expressions and markup, no markup characters added) or plain (arbitrary "
                              "text: names and numbers only); auto picks by what the text contains")
    rewrite.add_argument("--context", help="what the text is for: page or feature, who reads it, what "
                                           "must not change. Required for every rewrite except --keep, "
                                           "unless something is already filed beside the string — see "
                                           "`note` (#460)")
    rewrite.add_argument("--context-file", help="a file of context to send with the text, not instead of it")
    rewrite.add_argument("--max-words", type=int, help="length limit enforced before the rewrite is shown")
    rewrite.add_argument("--feedback", help="why the last attempt was rejected, sent to the model")
    rewrite.add_argument("--candidate", help="verify this file's text instead of asking the model")
    rewrite.add_argument("--apply", action="store_true", help="write the file, with the review marker "
                                                               "beside the string; needs --ticket")
    rewrite.add_argument("--ticket", type=int, help="the ticket this change belongs to, written into the "
                                                    "marker (#457). At most one ticket per commit, so the "
                                                    "one you are working is the one to name")
    rewrite.add_argument("--keep", action="store_true", help="record that this string was read and left "
                                                             "as it stands: writes the marker, changes no "
                                                             "text, makes no model call")
    rewrite.add_argument("--force", action="store_true", help="rewrite a string `scan` already reports as "
                                                              "reviewed (ok, keep or drift-with-the-same-"
                                                              "fingerprint)")
    rewrite.add_argument("--raw", action="store_true",
                         help="print only the rewritten text on stdout; the report goes to stderr, and "
                              "nothing is written to the file the text came from")
    rewrite.add_argument("--model",
                         default=_setting("DOCWRITER_MODEL", "BUNCHA_AI_DOCWRITER_MODEL") or DEFAULT_MODEL,
                         help=f"model id, or {DEFAULT_MODEL} to take the endpoint's first Gemma")
    rewrite.add_argument("--base-url", default=configured_base_url(),
                         help="the OpenAI-compatible endpoint to call (or DOCWRITER_BASE_URL / "
                              "BUNCHA_AI_BASE_URL; the /v1 suffix is optional)")
    rewrite.add_argument("--api-key", default=_setting("DOCWRITER_API_KEY", "BUNCHA_AI_API_KEY"),
                         help="client key for that endpoint")
    rewrite.add_argument("--key-file", help="read the client key from this file (avoids shell history); "
                                           "also read from DOCWRITER_KEY_FILE")
    rewrite.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    rewrite.add_argument("--max-tokens", type=int, default=None,
                         help=f"answer budget (default {DOCUMENT_MAX_TOKENS} for a document, "
                              f"800 for a node)")

    noting = sub.add_parser("note", help="record what one string is *for*, beside it: the explanation a "
                                         "later rewrite reads as context (no model call, no key)")
    noting.add_argument("--path", required=True, help="file holding the string: a template, a markdown "
                                                      "document, or the settings catalog module")
    noting.add_argument("--line", type=int, help="the string's line, as reported by `scan`")
    noting.add_argument("--key", help="in a settings catalog constant, the settings key the string belongs "
                                      "to: it survives a note or marker being written, a line number does "
                                      "not")
    noting.add_argument("--kind", choices=ALL_KINDS, help="when several strings share a key or a line")
    noting.add_argument("--text", help="the explanation, or on stdin with -. Omit it to read what is filed "
                                       "now")
    noting.add_argument("--remove", action="store_true", help="delete the note filed beside the string")
    noting.add_argument("--apply", action="store_true", help="write the file; without it the note is only "
                                                             "shown as a diff")
    return parser


def main(argv: list[str] | None = None, completer: Completer | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list":
        return _cmd_list(args)
    if args.command == "scan":
        # Reading is not a model call: `scan` needs no key, so it can be the first step of a pass inside a
        # test run or on a machine with no credential in it.
        return _cmd_scan(args)
    if args.command == "note":
        # Neither reading a note nor writing one asks anything of a model, so this too needs no key.
        return _cmd_note(args)
    if args.candidate or args.keep:
        # A hand-written candidate is checked without a model, and `--keep` asks for no rewrite at all:
        # neither needs a key, and a verdict that records "read, left alone" must work on a machine that
        # has no credential in it.
        return _cmd_rewrite(args, completer or complete)
    if not args.base_url:
        parser.error(missing_base_url_message())
    args.api_key = _resolve_api_key(args)
    if args.api_key is None:
        parser.error("no client key: pass --api-key or --key-file (or DOCWRITER_KEY_FILE), "
                     "or set DOCWRITER_API_KEY")
    return _cmd_rewrite(args, completer or complete)
