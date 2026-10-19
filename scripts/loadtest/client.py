"""Load-test client for the router's OpenAI-compatible ``/v1`` surface (#92, #93).

A thin ``httpx`` client — no extra dependencies — that lists the models the router advertises and
then sends well-formed requests to them over the chat and embedding routes. It is shared by the
functional probe (sequential + random) and the stress / soak load generators, and owns one connection
pool so keep-alive / connection reuse is real rather than a new socket per request.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"

# Models whose id strongly implies an embeddings-only endpoint. A chat request against those would
# only manufacture a spurious failure, so they are routed to /v1/embeddings instead. This is a
# heuristic floor: the /v1/models *list* carries no capability flags (only the per-model retrieve
# does), so the id is the reliable signal available at enumerate time.
_EMBED_ID_RE = re.compile(
    r"(embed|bge|e5|gte|nomic|jina-embed|snowflake-arctic-embed|bce|mxbai|arctic-embed)", re.IGNORECASE,
)


@dataclass(frozen=True)
class ModelSpec:
    """One advertised model, with the router's namespaced public id and a chat-vs-embedding hint."""

    id: str
    owned_by: str = ""
    embedding: bool = False


@dataclass
class Outcome:
    """The result of exercising one model: which route was used, the outcome, and timing."""

    model_id: str
    endpoint: str
    ok: bool
    status_code: int = 0
    latency_ms: int = 0
    ttfb_ms: int | None = None
    error: str | None = None
    detail: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # #96: feature-mode extras — which single feature this request tested, and whether a
    # tool_calls response actually came back (the tool-calling mode's pass criterion).
    feature: str = ""
    tool_calls: bool = False

    @property
    def status_class(self) -> str:
        if not self.status_code:
            return "transport"
        return f"{self.status_code // 100}xx"


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile over samples; 0.0 when empty."""
    if not values:
        return 0.0
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return float(ordered[k])


def _error_message(payload: dict | None) -> str:
    if not payload:
        return "no_json_body"
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or err.get("message") or "engine_error")
    return "engine_error"


def _payload_has_tool_calls(payload: dict | None) -> bool:
    """True when a chat completion response carries at least one tool call (#96 tool mode)."""
    if not isinstance(payload, dict):
        return False
    for choice in payload.get("choices") or []:
        if isinstance(choice, dict):
            message = choice.get("message")
            if isinstance(message, dict) and message.get("tool_calls"):
                return True
    return False


def _truncate(text: Any, limit: int = 180) -> str | None:
    if text is None:
        return None
    s = text if isinstance(text, str) else json.dumps(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


class RouterClient:
    """Authenticated client for the router's OpenAI-compatible API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        *,
        timeout: float = 60.0,
        max_connections: int = 20,
        verify: bool = True,
    ) -> None:
        limits = httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections)
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=httpx.Timeout(timeout),
            limits=limits,
            verify=verify,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> RouterClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def list_models(self) -> list[ModelSpec]:
        """Enumerate every model this key may route to (concrete + virtual profiles)."""
        resp = await self._http.get("/v1/models")
        resp.raise_for_status()
        data = resp.json().get("data", [])
        specs = [
            ModelSpec(
                id=str(entry["id"]),
                owned_by=str(entry.get("owned_by", "")),
                embedding=bool(_EMBED_ID_RE.search(str(entry.get("id", "")))),
            )
            for entry in data
            if isinstance(entry, dict) and entry.get("id")
        ]
        specs.sort(key=lambda s: s.id)
        return specs

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        """Send one well-formed request to ``spec`` on the appropriate route."""
        if spec.embedding:
            return await self._post_json(spec, "/v1/embeddings", {"model": spec.id, "input": prompt})
        body = {
            "model": spec.id,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1,
        }
        if stream:
            return await self._stream_chat(spec, body)
        return await self._post_json(spec, "/v1/chat/completions", body)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict[str, Any], stream: bool) -> Outcome:
        """Send one pre-shaped **feature body** (#96) on the chat route, flagged with its feature.

        The caller (features.py) owns the body so every request tests exactly one feature; the
        client just executes it on the chosen transport and annotates the outcome (tool_calls
        detection works for both JSON and SSE responses).
        """
        if stream:
            return await self._stream_chat(spec, {**body, "stream": True}, feature=feature)
        return await self._post_json(spec, "/v1/chat/completions", body, feature=feature)

    async def _post_json(
        self, spec: ModelSpec, endpoint: str, body: dict[str, Any], *, feature: str = "",
    ) -> Outcome:
        start = time.perf_counter()
        try:
            resp = await self._http.post(endpoint, json=body)
        except httpx.HTTPError as exc:
            return Outcome(spec.id, endpoint, False, error=f"transport_error:{exc.__class__.__name__}",
                           feature=feature)
        latency_ms = int((time.perf_counter() - start) * 1000)
        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError):
            payload = None
        if resp.status_code == 200:
            usage = (payload or {}).get("usage") if isinstance(payload, dict) else None
            usage = usage if isinstance(usage, dict) else {}
            return Outcome(
                spec.id, endpoint, True, resp.status_code, latency_ms,
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                feature=feature, tool_calls=_payload_has_tool_calls(payload),
            )
        return Outcome(
            spec.id, endpoint, False, resp.status_code, latency_ms,
            error=_error_message(payload), detail=_truncate((payload or {}).get("error") if payload else resp.text),
            feature=feature,
        )

    async def _stream_chat(self, spec: ModelSpec, body: dict[str, Any], *, feature: str = "") -> Outcome:
        """Exercise the SSE streaming path and measure time-to-first-byte (keep-alive under stream)."""
        endpoint = "/v1/chat/completions"
        body = {**body, "stream": True}
        start = time.perf_counter()
        ttfb_ms: int | None = None
        chunks = 0
        tool_calls = False
        try:
            async with self._http.stream("POST", endpoint, json=body) as resp:
                if resp.status_code != 200:
                    payload_text = (await resp.aread()).decode("utf-8", "replace")
                    return Outcome(spec.id, endpoint, False, resp.status_code,
                                   int((time.perf_counter() - start) * 1000), error=f"http_{resp.status_code}",
                                   feature=feature, detail=_truncate(payload_text))
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    if ttfb_ms is None:
                        ttfb_ms = int((time.perf_counter() - start) * 1000)
                    chunks += 1
                    if '"tool_calls"' in line:  # SSE delta carrying a tool call (#96 tool mode)
                        tool_calls = True
                    if line.startswith("data:") and "[DONE]" in line:
                        break
        except httpx.HTTPError as exc:
            return Outcome(spec.id, endpoint, False, error=f"stream_error:{exc.__class__.__name__}",
                           feature=feature)
        latency_ms = int((time.perf_counter() - start) * 1000)
        return Outcome(spec.id, f"{endpoint} (stream)", True, 200, latency_ms, ttfb_ms=ttfb_ms,
                       detail=f"chunks={chunks}", feature=feature, tool_calls=tool_calls)
