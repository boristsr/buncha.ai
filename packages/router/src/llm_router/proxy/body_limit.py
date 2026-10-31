"""The response-side body cap (#266): an answer the router may not hold is refused, not buffered.

The request side has had caps since §7 — `max_request_body_bytes`, and #208's tighter one for
keyless traffic. Nothing bounded the other direction. #106's pass measured what that costs: an engine
answering 48 MB cost the router +50 MB RSS on the direct path and +48 MB over a tunnel, and an agent
that streams `res_data` frames forever with a client that has stopped reading put 120 MB in the
router's memory with no refusal on either side.

The cap is `Settings.max_response_body_bytes` — the same size as the request cap, so an operator who
configures nothing gets one ceiling in both directions. It applies to the answers the router
**buffers**: a non-streaming request, an upstream 5xx whose body may be relayed after failover, an
upstream rejection, a cold-model answer. The streaming doors hand chunks onward as they arrive and
accumulate nothing, so a long generation is not this cap's business — refusing one would break
legitimate answers for no memory saving.

What happens on refusal: the router answers its own `502 response_too_large` and records a row. It
does not truncate. A body cut at the cap is an answer the caller cannot verify — a truncated JSON
object, a half-complete completion presented as a 200 — and the caller's only clue would be the byte
count. The fault is the upstream's, so the row is attributed to the server that produced it.

The cap has a second job on the tunnel (`tunnel/registry.py`): a tunneled answer arrives as
`res_data` frames whether or not anyone is reading them, so the registry counts the **unread** bytes
of each in-flight request against this same ceiling and fails the one request that outgrows it. A
client that reads promptly never sees that bound, whatever the answer's length; what it bounds is the
120 MB #106 measured sitting in the router behind a client that had stopped reading.
"""
from __future__ import annotations

import httpx

from .errors import OpenAIAPIError, fmt_cap

# The `error_class` on the request-log row, and the `code` on the envelope: one name for the one
# condition, so a filter on the Requests page and a client's error code agree (#271's vocabulary).
ANSWER_TOO_LARGE = "response_too_large"


class AnswerBufferOverflow(httpx.ReadError):
    """A tunneled agent put more unread answer into the router than the cap allows (#266, half 2).

    This is the tunnel's own detection, and it lives here so the response cap has one vocabulary: the
    agent's frames arrive whether or not anyone is reading them — a WebSocket gives the router no
    backpressure it can push back on without stalling every *other* request multiplexed on that
    connection, which is what #263 and #265 exist to prevent — so the registry fails the one request
    whose frames outgrew the cap and raises this on its body stream.

    It is an `httpx.ReadError` on purpose. #264's rule is that every failure this transport reports is
    on the transport's own vocabulary, because the dispatch loop's slot-releasing arm reads that name;
    a builtin `ConnectionError` escaping the tunnel is what leaked a queue slot. Subclassing keeps
    discovery's and the health monitor's `except httpx.HTTPError` arms working for a probe whose
    answer outgrew the buffer.

    `read_answer` turns it into `answer_too_large`, so a buffered tunneled read refuses with the same
    `502 response_too_large` and the same ledger row as a direct-mode answer of the same size. On a
    streamed response there is no status line left to change, so it surfaces as the mid-stream failure
    it is: the wire adapter's terminal error event, naming the cap in its message.
    """


def answer_too_large(limit: int) -> OpenAIAPIError:
    """The refusal, in the door's own envelope: 502 · `upstream_error` · `response_too_large`.

    502 because the fault is the upstream's — the router is not too busy and the request was fine —
    and the message names the ceiling in the unit a reader reads it in, the same formatter the
    request-side caps use (#271).
    """
    return OpenAIAPIError(
        502,
        f"Upstream answer exceeds the {fmt_cap(limit)} limit",
        "upstream_error",
        code=ANSWER_TOO_LARGE,
    )


def declared_too_large(resp: httpx.Response, limit: int) -> bool:
    """Whether the head already says the answer is over the cap.

    The cheap half of the check: an engine that states `Content-Length` is refused without a byte of
    its body being consumed, which is the whole point on a tunnel, where the frames have already
    crossed by the time a running total could notice. A header that lies or is absent is caught by
    `read_answer`'s running total instead, so this being optimistic costs nothing.
    """
    declared = resp.headers.get("content-length")
    return declared is not None and declared.isdigit() and int(declared) > limit


async def read_answer(resp: httpx.Response, limit: int) -> bytes:
    """Read a buffered engine answer, refusing one over `limit` (#266).

    Two checks, because they catch different engines. `Content-Length` refuses an engine that says how
    much it intends to send without reading a byte of it — the cheap path, and the only one that also
    works on a tunnel, where a refusal after reading would mean the frames already crossed. The
    running total catches everything else: a chunked answer, a header that understates, an agent that
    sends more frames than its head announced. The refusal happens once the total passes the cap, so
    the router never holds more than the cap plus one chunk of an answer it has already refused.

    The caller closes the response and the client. Raising here deliberately does not: every site
    that reads an answer already closes both on every path, including the refusal, and closing from
    here would mean the read helper owns a lifecycle it cannot see — some callers still need the
    response object after reading it. On success the bytes are also stored on the response the way
    `httpx.Response.read()` stores them, so a caller that goes on to use `resp.content` or
    `resp.json()` sees exactly what `client.post` used to leave behind.

    A tunneled answer can also be refused from the *other* side: an agent whose frames outgrew the
    router's per-request buffer raises `AnswerBufferOverflow` mid-stream, before this read had a
    chance to total up to the cap. That is turned into the same refusal, so a caller cannot tell which
    transport refused it, and the ledger row reads `response_too_large` either way.
    """
    if declared_too_large(resp, limit):
        raise answer_too_large(limit)
    buf = bytearray()
    try:
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > limit:
                raise answer_too_large(limit)
    except AnswerBufferOverflow as exc:
        raise answer_too_large(limit) from exc
    content = bytes(buf)
    # httpx's own `read()` marks a streamed response as read by setting `_content`; doing the same
    # here is what keeps `resp.content` and `resp.json()` working for callers that hold the response.
    resp._content = content
    return content
