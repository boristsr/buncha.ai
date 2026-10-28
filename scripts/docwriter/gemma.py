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
) -> str:
    """The rewritten text (placeholders intact), or :class:`RewriteError`.

    ``client`` is injected by the tests so no run of the suite touches a network or an engine.
    """
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(prose, context, max_words, feedback)},
        ],
        "temperature": 0.3,
        "max_tokens": 800,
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
        content = response.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RewriteError(f"unexpected response shape from {model}: {exc}") from exc
    text = _clean(content or "")
    if not text:
        raise RewriteError(f"{model} returned an empty rewrite")
    return text
