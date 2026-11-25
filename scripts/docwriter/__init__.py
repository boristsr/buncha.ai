"""Documentation and UI-text rewriting tool, grounded in the code it describes (#109).

The workflow the maintainer asked for is four steps, and this package implements exactly those four
and nothing more:

1. **Read.** Take the text as it stands today — a docs paragraph, one section, or one UI string
   (a ``title="…"`` tooltip, a page intro, a hint) — and work on a copy. The file is not touched
   until step 4.
2. **Rewrite with context.** Send the copy to a Gemma model over ``/v1/chat/completions``, together with
   a note about what the text is for: which page or feature it belongs to, who reads it, what must not
   change. The instruction to the model is to keep every fact, keep technical names, ids, paths and
   numbers exactly, and add nothing. Any OpenAI-compatible endpoint works; the default is the
   maintainer's Gemma 4 router.
3. **Verify.** The agent reads the rewrite against the code it describes. The tool helps by printing
   the checks it can do deterministically — placeholders restored, identifiers preserved, no invented
   names, length limit, no markup added, English only — and refusing to go further when one fails.
   Which markup rules apply depends on where the text is going: a template attribute keeps them all, a
   markdown document keeps its fences and headings, and text with no markup contract (``--guard plain``)
   is held to the names and numbers only.
4. **Replace.** The rewrite is printed as a unified diff; the file is written only with ``--apply``.

Run it as a module from the repo root::

    python -m scripts.docwriter list --kind title
    python -m scripts.docwriter scan --state todo
    python -m scripts.docwriter rewrite --path packages/router/src/llm_router/templates/servers.html \\
        --line 150 --context "Status badge on the servers table. Says why a degraded server is excluded." \\
        --max-words 30 --apply
    echo 'Some prose from anywhere' | python -m scripts.docwriter rewrite --text - \\
        --context "Release note for operators."

``scan`` (#458) is step 1 for a page you have not worked before: it reports every interface string in the
repo — templates, docs and the settings catalog — with the review state recorded beside it (#457) and the
tests that quote it verbatim. ``list`` is the same reading with less. ``README.md`` in this package documents
every flag. The call is one ``/v1`` request, the same surface an inference client uses, so the tool dogfoods
the proxy wherever the key points.
"""
from __future__ import annotations

from .cli import main

__all__ = ["main"]
