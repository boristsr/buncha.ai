"""Whole-block rewriting: a section, a page of prose, or an entire markdown article (#109).

The node-level path in :mod:`scripts.docwriter.nodes` answers "this tooltip is clumsy". This module answers
the bigger question — "this variable description, this section, this whole article reads like it was
written for the person who implemented the feature". A block goes to the model as one piece of text with
its surrounding context, the way an agent would hand it to a sub-agent, and comes back as one block to be
read against the code before it is substituted.

What that means for the guard: a markdown file is prose *around* things that are not prose. Code fences,
tables, inline code, links and HTML comments are lifted out and replaced by ``[[Pn]]`` markers before the
model sees the text, so it cannot re-indent an example, reflow a table, re-quote a route path, or invent a
new code block. The checks then verify the structure came back: the same fenced blocks in the same order,
the same heading spine, every identifier and number, no invented markup, no CJK.

Every scan here is fence-aware. A ``# comment`` inside a ``bash`` block is not a heading, and a ``|`` in a
fenced example is not a table row; treating fenced lines as prose would reject a faithful rewrite, which is
worse than not having the check at all.
"""
from __future__ import annotations

import re
from collections import Counter

from .spans import Guarded, added_placeholders, contains_cjk, identifiers, numbers, word_count

# Multi-line spans are written with [\s\S] rather than re.DOTALL: the combined pattern below must not
# turn on DOTALL, or a greedy "." in the table branch would swallow the file from the first "|" onwards
# and the prose after a table would never reach the model. A closing fence must also start a line, which
# is what markdown requires and what stops one stray backtick in prose from eating half the file.
_FENCE_RE = re.compile(r"```[^\n]*\n[\s\S]*?^```[ \t]*$", re.MULTILINE)
_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_TABLE_RE = re.compile(r"(?:^[ \t]*\|[^\n]*(?:\n|$))+", re.MULTILINE)
_LINK_RE = re.compile(r"\[[^\]\n]*\]\([^)\n]+\)")
# A code span may wrap across lines — markdown turns those newlines into spaces — but only across one
# line break and never across a blank line. Without that bound an orphan backtick in scratch prose pairs
# with the next span's opening backtick and lifts whole paragraphs as one "span": the prose silently
# stops reaching the model while every check still passes.
_INLINE_CODE_RE = re.compile(r"``[^`\n]*(?:\n[^`\n]+)?``|`[^`\n]*(?:\n[^`\n]+)?`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$", re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"\[\[P(\d+)\]\]")

# Lifted in this order: a fence goes first, so a shell comment or a `|` inside an example cannot be read as
# a heading or a table, and its inline code cannot be lifted twice.
_DOCUMENT_SPAN_RE = re.compile(
    "|".join(f"(?:{pattern.pattern})" for pattern in
             (_FENCE_RE, _COMMENT_RE, _TABLE_RE, _LINK_RE, _INLINE_CODE_RE)),
    re.MULTILINE,
)

# A document rewrite may not create markup, but unlike a UI node it is allowed to *use* the characters
# markdown prose already contains: quotes in a sentence, an angle-bracketed placeholder, braces in a path.
# A backtick is the one thing that would smuggle in new inline code or a new fence.
_FORBIDDEN_IN_DOCUMENT = ("`",)


def looks_like_markdown(text: str) -> bool:
    """True when the text carries markdown structure worth protecting: a fence, a table, a heading,
    inline code or a link.

    The choice matters because the two guards protect different things: a markdown block hides fenced
    examples, tables, links and inline code, a template block hides Jinja expressions and markup. A single
    documentation sentence with a ```setting_name``` in it is markdown — under the template guard its
    backtick would be rejected as invented markup. Auto-detection is a default, not a decision:
    ``--guard`` overrides it.
    """
    return bool(_FENCE_RE.search(text) or _TABLE_RE.search(text) or _HEADING_RE.search(text)
                or _INLINE_CODE_RE.search(text) or _LINK_RE.search(text))


def fence_mask(text: str) -> list[bool]:
    """True for every line inside a fenced code block, including the fence lines themselves."""
    masked: list[bool] = []
    open_fence = False
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("```"):
            open_fence = not open_fence
            masked.append(True)
            continue
        masked.append(open_fence)
    return masked


def headings(text: str) -> list[tuple[int, int, str]]:
    """Every heading outside a code block, as ``(line_index, level, title)``."""
    lines = text.splitlines(keepends=True)
    found: list[tuple[int, int, str]] = []
    for index, (line, inside) in enumerate(zip(lines, fence_mask(text), strict=True)):
        if inside:
            continue
        match = _HEADING_RE.match(line)
        if match:
            found.append((index, len(match.group(1)), match.group(2)))
    return found


def sections(text: str) -> list[tuple[int, int, int, str]]:
    """Headings as sections: ``(start_line, end_line, level, title)``.

    A section runs to the next heading of the same level or shallower, and owns its own heading line, so
    replacing a section replaces its heading too.
    """
    found = headings(text)
    stop = len(text.splitlines(keepends=True))
    out: list[tuple[int, int, int, str]] = []
    for position, (start, level, title) in enumerate(found):
        end = stop
        for next_start, next_level, _ in found[position + 1:]:
            if next_level <= level:
                end = next_start
                break
        out.append((start, end, level, title))
    return out


def find_section(text: str, title: str) -> tuple[int, int, int, str] | None:
    """The first section whose heading contains ``title`` (case-insensitive), or ``None``."""
    needle = title.strip().lower()
    for section in sections(text):
        if needle in section[3].lower():
            return section
    return None


def guard_document(text: str) -> Guarded:
    """Lift every non-prose block out of a markdown document, leaving ``[[Pn]]`` markers behind."""
    if _PLACEHOLDER_RE.search(text):
        raise ValueError("text already contains a [[Pn]] placeholder")
    spans: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return f"[[P{len(spans) - 1}]]"

    return Guarded(prose=_DOCUMENT_SPAN_RE.sub(_sub, text), spans=tuple(spans))


def _structure_failures(original: str, revised: str) -> list[str]:
    """Fenced blocks and the heading spine, compared in order — the layout rules, shared by both checks.

    The spine is compared by *level* only, exactly as the refusal says: a rewrite that renames a heading
    keeps the document's shape, and one that adds, drops or re-levels a heading does not. Comparing the
    titles too would reject the first, which is a normal clarity edit on a section title.
    """
    failures: list[str] = []
    before_fences = _FENCE_RE.findall(original)
    after_fences = _FENCE_RE.findall(revised)
    if before_fences != after_fences:
        failures.append(
            f"code blocks changed: {len(before_fences)} before, {len(after_fences)} after "
            "(every fenced example must come back byte-for-byte, in the same place)"
        )

    before = [level for _, level, _ in headings(original)]
    after = [level for _, level, _ in headings(revised)]
    if before != after:
        failures.append(
            "heading spine changed: a rewrite may reword a heading but not add, drop or re-level one "
            f"({len(before)} before, {len(after)} after)"
        )
    return failures


def _prose_failures(original: str, revised: str, *, max_words: int | None = None) -> list[str]:
    """The name/number/length rules, identical for a model's answer and a hand-written block."""
    failures: list[str] = []
    lost = identifiers(original) - identifiers(revised)
    invented = identifiers(revised) - identifiers(original)
    if lost:
        failures.append(f"identifiers dropped: {', '.join(sorted(lost))}")
    if invented:
        failures.append(f"identifiers added: {', '.join(sorted(invented))}")

    lost_numbers = numbers(original) - numbers(revised)
    if lost_numbers:
        failures.append(f"numbers dropped: {', '.join(sorted(lost_numbers))}")

    if max_words is not None and word_count(revised) > max_words:
        failures.append(f"too long: {word_count(revised)} words, limit {max_words}")

    if contains_cjk(revised):
        failures.append("non-English text: rewrite English first, then translate it separately")
    return failures


def check_document(original: str, rewrite: str, *, max_words: int | None = None) -> list[str]:
    """Deterministic verdict on a model's answer for a whole block: empty means every check passed.

    Structure first, because a rewrite that drops a section is not a clarity problem — it is a lost fact.
    Then the same name, number and CJK rules a node gets, with a document's allowance for the characters
    markdown prose already uses (quotes, angle brackets, braces); a backtick is still refused, because that
    is how a model would smuggle in new inline code or a new fence.
    """
    guarded = guard_document(original)
    try:
        restored = guarded.restore(rewrite)
    except ValueError as exc:
        return [f"protected blocks: {exc}"]

    failures = _structure_failures(original, restored)
    echoed = added_placeholders(guarded.prose, rewrite)
    if echoed:
        failures.append(f"placeholders added: {', '.join(echoed)}")
    added = [char for char in _FORBIDDEN_IN_DOCUMENT if char in rewrite]
    if added:
        failures.append(f"markup characters added: {' '.join(added)} (protected blocks arrive as [[Pn]])")
    return failures + _prose_failures(original, restored, max_words=max_words)


def check_document_plain(original: str, candidate: str, *, max_words: int | None = None) -> list[str]:
    """The same verdict on a complete block that already has its fences, tables and links in place.

    :func:`check_document` is for an answer carrying ``[[Pn]]`` markers. A block written by the agent has
    its markup in it, so there is nothing to restore: the two texts are compared as they stand, the
    protected blocks as a multiset (moving a table under a different heading is a legitimate edit, losing
    one never is) and the layout rules against the candidate itself.
    """
    before, after = guard_document(original), guard_document(candidate)
    failures = _structure_failures(original, candidate)
    echoed = added_placeholders(original, candidate)
    if echoed:
        failures.append(f"placeholders added: {', '.join(echoed)}")

    lost = Counter(before.spans) - Counter(after.spans)
    gained = Counter(after.spans) - Counter(before.spans)
    if lost:
        failures.append(f"protected blocks dropped: {', '.join(sorted(lost))}")
    if gained:
        failures.append(f"protected blocks added: {', '.join(sorted(gained))}")

    added = [char for char in _FORBIDDEN_IN_DOCUMENT if char in after.prose]
    if added:
        failures.append(f"markup characters added outside a protected block: {' '.join(added)}")

    return failures + _prose_failures(original, candidate, max_words=max_words)
