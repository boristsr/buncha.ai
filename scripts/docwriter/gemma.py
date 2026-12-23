"""The model call: ask a Gemma to rewrite the copy (#109).

One POST to ``/v1/chat/completions`` with a client key, the guarded prose, and a note about what the
text is for. Nothing else: no chat session, no streaming, no tool loop. The point of the context note is
that the model is rewriting *this* string for *this* reader, which is what stops it inventing behaviour
the feature does not have.

Any OpenAI-compatible endpoint works. There is no built-in default: the copy pass runs while the
instance under test is being restarted, so it must not depend on one. The endpoint is configured from
``DOCWRITER_BASE_URL`` / ``BUNCHA_AI_BASE_URL`` (or a small file under ``~/.secrets`` or the checkout's
``secure_content/``) and is still the same ``/v1`` surface an inference client uses.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx

from .spans import PLACEHOLDER

# The endpoint comes from the environment or a local secret file, never a hard-coded host: the public tree
# must not point at the maintainer's own router. The path is appended by this module, never by the caller,
# so both ``https://host`` and ``https://host/v1`` name the same endpoint — see :func:`api_origin`.
BASE_URL_ENV_VARS: tuple[str, ...] = ("DOCWRITER_BASE_URL", "BUNCHA_AI_BASE_URL")
# Files an operator may leave the URL in instead of exporting it. The first non-empty one wins.
BASE_URL_FILE_NAMES: tuple[str, ...] = ("docwriter-base-url", "buncha-ai-base-url")
BASE_URL_FILE_DIRS: tuple[str, ...] = ("~/.secrets", "~/projects/llm_router_next/secure_content")
CHAT_PATH = "/v1/chat/completions"
MODELS_PATH = "/v1/models"
# The model, when the caller did not name one: resolved from the endpoint's own model list. Hard-coding a
# full id was wrong twice over — it went stale the moment the fleet changed, and it named a model on one
# server rather than a model, so a second endpoint could not be used at all.
DEFAULT_MODEL = "auto"
# The maintainer's models for this pass, in preference order. Matched on the model *name* rather than the
# whole id, because the router prefixes ids with the serving server's name and which machine holds a given
# weight is fleet state: `box-d/gemma-4-26B-A4B-it-MLX-8bit` today, the same model elsewhere tomorrow.
PREFERRED_MODEL_NAMES: tuple[str, ...] = (
    "gemma-4-26B-A4B-it-MLX-8bit",
    "gemma-4-31B-it-MLX-8bit",
)
# If none of those is on offer, take any model with this in its id.
MODEL_HINT = "gemma"
# Models that advertise themselves but cannot rewrite anything. The hint alone is not enough to tell a
# chat model from an embedding model — `box-d/embeddinggemma-2-bf16` contains "gemma" and answers
# /v1/models, and a chat completion against it is a call that cannot succeed.
_NON_CHAT_MARKERS: tuple[str, ...] = ("embedding", "embed", "rerank", "bge-", "mxbai", "nomic")
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_MAX_TOKENS = 800
# A whole article needs room to answer in full: a truncated document is not a failed call, it is a
# silently shortened one, so the document path asks for a much larger answer and refuses anything that
# looks cut off rather than applying half a rewrite.
DOCUMENT_MAX_TOKENS = 4000


def configured_base_url(extra_env: tuple[str, ...] = ()) -> str | None:
    """The endpoint from the environment or a secret file, or ``None`` when nothing is configured.

    ``extra_env`` is the tool-specific name that wins over the shared ones (``LOCALE_AUTHOR_BASE_URL``
    for the locale author). Files are read only after every environment variable is unset, so an
    exported value still overrides a stale file.
    """
    for name in (*extra_env, *BASE_URL_ENV_VARS):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    for directory in BASE_URL_FILE_DIRS:
        for filename in BASE_URL_FILE_NAMES:
            path = Path(directory).expanduser() / filename
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                return value
    return None


def missing_base_url_message(extra_env: tuple[str, ...] = ()) -> str:
    """The refusal when no endpoint is configured: names every env var and the file locations."""
    names = ", ".join(f"{name}" for name in (*extra_env, *BASE_URL_ENV_VARS))
    paths = " or ".join(f"{directory}/{BASE_URL_FILE_NAMES[0]}" for directory in BASE_URL_FILE_DIRS)
    return (f"no endpoint: pass --base-url, set {names}, or put the URL in {paths}")


def api_origin(base_url: str) -> str:
    """The scheme+host of ``base_url``: no trailing slash, and no ``/v1``.

    Callers copy an endpoint from wherever — a README (``https://host``) or an inference client's config
    (``https://host/v1``) — and this module owns the paths, so it strips the version prefix rather than
    asking for ``/v1/v1/chat/completions``.
    """
    origin = base_url.strip().rstrip("/")
    if origin.endswith("/v1"):
        origin = origin[: -len("/v1")]
    return origin


SYSTEM_PROMPT = (
    "You rewrite documentation and interface text for the buncha.ai project.\n"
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
    "You rewrite documentation and interface text for the buncha.ai project into plainer, friendlier "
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


def list_models(base_url: str, api_key: str, timeout: float, client: httpx.Client | None = None) -> list[str]:
    """Every model id the endpoint advertises — for ``--model auto``, and for a useful error message."""
    http = client or httpx.Client(base_url=api_origin(base_url), timeout=timeout)
    own = client is None
    try:
        response = http.get(
            MODELS_PATH,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    except httpx.HTTPError as exc:
        raise RewriteError(f"could not reach {api_origin(base_url)}{MODELS_PATH}: {exc}") from exc
    finally:
        if own:
            http.close()
    if response.status_code >= 400:
        raise RewriteError(
            f"{api_origin(base_url)}{MODELS_PATH} answered {response.status_code}: "
            f"{response.text[:300]}"
        )
    try:
        data = response.json()["data"]
    except (KeyError, TypeError, ValueError) as exc:
        raise RewriteError(f"{MODELS_PATH} did not return a model list: {exc}") from exc
    return [str(item["id"]) for item in data if isinstance(item, dict) and item.get("id")]


def _is_chat_model(model_id: str) -> bool:
    """False for the models that advertise themselves but answer no completion."""
    lowered = model_id.lower()
    return not any(marker in lowered for marker in _NON_CHAT_MARKERS)


def resolve_model(
    base_url: str,
    api_key: str,
    model: str,
    timeout: float,
    client: httpx.Client | None = None,
) -> str:
    """``auto`` becomes this endpoint's copy-writing Gemma; any other value is used exactly as written.

    The id used to be hard-coded to one model on one server, which made every other endpoint a manual
    ``--model`` and broke the moment that server's allowlist changed. Resolution is therefore ordered:
    the maintainer's models by name, then any chat-capable model carrying the hint, then a refusal. The
    last step matters — "first id containing `gemma`" picks `embeddinggemma` off a real fleet, and an
    embedding model is a call that cannot succeed.

    A key that is allowed to complete but not to list, or a gateway that does not advertise models, gets a
    refusal that says to name the model — never a guess at an id that may not exist here.
    """
    if model != DEFAULT_MODEL:
        return model
    try:
        models = list_models(base_url, api_key, timeout, client=client)
    except RewriteError as exc:
        raise RewriteError(
            f"--model auto needs {MODELS_PATH} to name the model, and that call failed: {exc}. "
            "Pass an explicit --model id instead."
        ) from None
    for wanted in PREFERRED_MODEL_NAMES:
        matches = [m for m in models if m.lower().endswith(wanted.lower()) or wanted.lower() in m.lower()]
        if matches:
            return matches[0]
    chat = [m for m in models if MODEL_HINT in m.lower() and _is_chat_model(m)]
    if chat:
        return chat[0]
    raise RewriteError(
        f"{api_origin(base_url)} advertises no chat model containing '{MODEL_HINT}'. Name one with --model. "
        f"It advertises: {', '.join(models) if models else 'nothing'}"
    )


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
    user_prompt: str | None = None,
    temperature: float = 0.3,
) -> str:
    """The rewritten text (placeholders intact), or :class:`RewriteError`.

    ``client`` is injected by the tests so no run of the suite touches a network or an engine.
    ``block=True`` sends the block-level brief — one whole section or article instead of one UI node —
    with the roomier answer budget that implies.

    ``model="auto"`` is resolved against the endpoint's own ``/v1/models`` here rather than in the CLI, so
    the value a caller passes always names this endpoint.

    ``user_prompt`` replaces the prompt builder wholesale, for a caller that needs the *same call* —
    model, guard against a truncated answer, the wrapper a chat model tends to add stripped off — with a
    different ask shape. That is what `scripts/locale/author.py` does: it translates a numbered batch of
    UI strings, which is neither the node brief nor the document brief. ``prose``, ``context`` and
    ``feedback`` are then the caller's business and go unused.

    ``temperature`` defaults to the docwriter's 0.3, which is what a clarity pass wants and what every
    existing call gets. A flavour pass wants something above it: the same rewrite at 0.3 reads as the
    original with two words changed, which is exactly the outcome #498 replaced.
    """
    if user_prompt is None:
        build = build_block_prompt if block else build_user_prompt
        user_prompt = build(prose, context, max_words, feedback)
    if max_tokens is None:
        max_tokens = DOCUMENT_MAX_TOKENS if block else DEFAULT_MAX_TOKENS
    own = client is None
    http = client or httpx.Client(base_url=api_origin(base_url), timeout=timeout)
    try:
        model = resolve_model(base_url, api_key, model, timeout, client=http)
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system or (DOCUMENT_SYSTEM_PROMPT if block else SYSTEM_PROMPT)},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        response = http.post(
            CHAT_PATH,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
    except httpx.HTTPError as exc:
        # A request the endpoint is still holding in its queue is indistinguishable from a dead one here.
        # Since #409 the router may hold a caller for 600 s, which is longer than this call's own timeout,
        # so a *working* request used to arrive as forty lines of httpx internals; `list_models` had this
        # guard and `complete` did not. The timeout in force is part of the diagnosis because `--timeout`
        # is the thing the caller can actually change.
        raise RewriteError(
            f"could not get a completion from {api_origin(base_url)}{CHAT_PATH} with model '{model}' "
            f"after {timeout:g}s: {exc}. The endpoint may still be holding the request in its queue — "
            "pass --timeout above that (the router's queue_wait_timeout_s defaults to 600), or name a "
            "less loaded model with --model"
        ) from exc
    finally:
        if own:
            http.close()
    if response.status_code != 200:
        raise RewriteError(
            f"{api_origin(base_url)}{CHAT_PATH} answered {response.status_code} for model '{model}': "
            f"{response.text[:300]}"
        )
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
