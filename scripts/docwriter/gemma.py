"""The model call: ask a Gemma served by the router to rewrite the copy (#109).

One POST to ``/v1/chat/completions`` with a client key, the guarded prose, and a note about what the
text is for. Nothing else: no chat session, no streaming, no tool loop. The point of the context note is
that the model is rewriting *this* string for *this* reader, which is what stops it inventing behaviour
the feature does not have.

Speaking through the router rather than to an engine directly is deliberate — the same ``/v1`` surface an
inference client uses, so the rewrite path exercises the proxy the project is built on.
"""
from __future__ import annotations

from typing import Any

import httpx

from .spans import PLACEHOLDER

# The maintainer's model for this pass: Gemma 4 26B on box-anon, added to that server's allowlist so
# the router advertises it (#223 comment 5516). Any Gemma the router serves works — pass --model.
DEFAULT_MODEL = "box-anon/gemma-4-26B-A4B-it-MLX-8bit"
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_MAX_TOKENS = 800
# A whole article needs room to answer in full: a truncated document is not a failed call, it is a
# silently shortened one, so the document path asks for a much larger answer and refuses anything that
# looks cut off rather than applying half a rewrite.
DOCUMENT_MAX_TOKENS = 4000

SYSTEM_PROMPT = (
    "You rewrite documentation and interface text for the LLM Router project.\n"
    "Rules, in order of importance:\n"
    "1. Keep every fact. Do not add, drop, soften or strengthen a claim.\n"
    "2. Keep technical names exactly: model ids, setting keys, endpoint paths, column names, numbers, "
    "and ticket numbers like #140.\n"
    f"3. Keep every {PLACEHOLDER.format(index='n')} placeholder exactly once, in the same position. "
    "It stands for markup or a template expression that must not be edited.\n"
    "4. Plain English prose only: no markup, no quotes around the text, no explanation, no headings.\n"
    "5. Make it clearer and shorter than the original. Prefer short sentences and one idea per "
    "sentence. If you cannot improve it, return the original text unchanged."
)

# The block-level brief: one whole piece of writing — a section, an article, a template block, a group of
# field descriptions — rewritten as a whole. Same discipline as the node prompt, but worded for whatever
# the placeholders stand for (markdown blocks or template markup), because at this size the thing most
# likely to go wrong is the layout rather than a single token.
DOCUMENT_SYSTEM_PROMPT = (
    "You rewrite documentation and interface text for the LLM Router project into plainer, friendlier "
    "English.\n"
    "Rules, in order of importance:\n"
    "1. Keep every fact. Do not add, drop, soften or strengthen a claim.\n"
    "2. Keep technical names exactly: model ids, setting keys, endpoint paths, column and field names, "
    "file paths, numbers, and ticket numbers like #140.\n"
    f"3. Keep every {PLACEHOLDER.format(index='n')} placeholder exactly once, in the same place. Each one "
    "stands for text you must not rewrite: a code block, a table, inline code, a link, a comment, "
    "or a template expression such as a value the program fills in.\n"
    "4. Keep the layout: the same headings in the same order at the same level, the same lines and "
    "tags around the placeholders, and no new sections. Reword what a heading says if it helps, but "
    "never add or remove one.\n"
    "5. Write no markup of your own: no code fence, no inline code, no table, no tag.\n"
    "6. Plain English a reader can follow on a tablet: short sentences, one idea each. Leave a sentence "
    "alone if it is already clear.\n"
    "7. Return the rewritten text alone: no preamble, no explanation, no quotes around it."
)


class RewriteError(RuntimeError):
    """The model call or its answer was unusable — never a silent fallback to the original."""


def build_user_prompt(prose: str, context: str, max_words: int | None, feedback: str | None) -> str:
    parts = [
        f"What this text is: {context.strip()}",
        "Rewrite it.",
        f"Text:\n{prose.strip()}",
    ]
    if max_words is not None:
        parts.append(f"Use at most {max_words} words.")
    if feedback:
        parts.append(f"The last attempt was rejected because: {feedback.strip()}. Do not repeat that.")
    return "\n\n".join(parts)


def build_block_prompt(block: str, context: str, max_words: int | None, feedback: str | None) -> str:
    """The block-level ask: rewrite this whole piece of writing, keep everything technical intact."""
    parts = [
        f"What this text is, who reads it, and what it must stay true to:\n{context.strip()}",
        "Rewrite the text below in friendlier, plainer English. Change wording and sentence length only. "
        "Keep every technical term, name, number and every placeholder exactly as it appears.",
        f"Text:\n{block.strip()}",
    ]
    if max_words is not None:
        parts.append(f"Keep it close to the original length: at most {max_words} words.")
    if feedback:
        parts.append(f"The last attempt was rejected because: {feedback.strip()}. Do not repeat that.")
    return "\n\n".join(parts)


def _clean(content: str) -> str:
    """Strip the wrapper a chat model tends to add: fences, a lead-in line, surrounding quotes."""
    text = content.strip()
    if text.startswith("```"):
        _, _, rest = text.partition("\n")
        text = rest.rsplit("```", 1)[0].strip()
    for quote in ('"', "'", "`"):
        if text.startswith(quote) and text.endswith(quote) and len(text) > 1:
            text = text[1:-1].strip()
    return text


def complete(
    prose: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    context: str,
    max_words: int | None = None,
    feedback: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    client: httpx.Client | None = None,
    system: str | None = None,
    max_tokens: int | None = None,
    block: bool = False,
) -> str:
    """The rewritten text (placeholders intact), or :class:`RewriteError`.

    ``client`` is injected by the tests so no run of the suite touches a network or an engine.
    ``block=True`` sends the block-level brief — one whole section or article instead of one UI node —
    with the roomier answer budget that implies.
    """
    prompt = build_block_prompt if block else build_user_prompt
    if max_tokens is None:
        max_tokens = DOCUMENT_MAX_TOKENS if block else DEFAULT_MAX_TOKENS
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system or (DOCUMENT_SYSTEM_PROMPT if block else SYSTEM_PROMPT)},
            {"role": "user", "content": prompt(prose, context, max_words, feedback)},
        ],
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }
    own = client is None
    http = client or httpx.Client(base_url=base_url, timeout=timeout)
    try:
        response = http.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
    finally:
        if own:
            http.close()
    if response.status_code != 200:
        raise RewriteError(f"{model} answered {response.status_code}: {response.text[:300]}")
    try:
        choice = response.json()["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RewriteError(f"unexpected response shape from {model}: {exc}") from exc
    if choice.get("finish_reason") == "length":
        # Half a document is not a shorter document: applying it would delete the rest of the file.
        raise RewriteError(
            f"{model} ran out of room at {max_tokens} tokens; pass --max-tokens larger, or rewrite a "
            "smaller block with --heading"
        )
    text = _clean(content or "")
    if not text:
        raise RewriteError(f"{model} returned an empty rewrite")
    return text


def complete_block(
    text: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    context: str,
    max_words: int | None = None,
    feedback: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_tokens: int = DOCUMENT_MAX_TOKENS,
    client: httpx.Client | None = None,
) -> str:
    """One whole block — a section, a page, an article, a template chunk — rewritten in one call."""
    return complete(
        text, base_url=base_url, api_key=api_key, model=model, context=context,
        max_words=max_words, feedback=feedback, timeout=timeout, client=client,
        system=DOCUMENT_SYSTEM_PROMPT, max_tokens=max_tokens, block=True,
    )
