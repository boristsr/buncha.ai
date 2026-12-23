"""Tunnel wire protocol — all-JSON framing (§4, decision D1).

Message types: hello / welcome / ping / pong / req / req_data / res / res_data /
cancel / error. Binary payloads are base64-encoded inside JSON, and a body of any size
travels as a run of `req_data` / `res_data` frames with `fin` set on the last one.
A binary-framing upgrade path is reserved via the protocol version field.

The `hello` frame carries `agent_version` and, since #626, `agent_build` (`source`, `commit`,
`image_version`) — what the tunnel host says it is running. Nothing is version-gated on the frame, so
each field is optional on read in both directions: a router older than the field ignores it, an agent
older than the field sends no `agent_build` at all, and neither is an error. See
:func:`parse_agent_build` for what the router keeps of it and for the rule that the value is telemetry
rather than evidence.

An `error` frame is about one request: it carries the `id` of the request it refers to, and the
router fails only that request (#263). A frame with no id, or an id this connection never issued,
fails nothing — it is logged as `tunnel_error_frame_unattributed` and the connection carries on,
because such a frame says nothing about a request the router can fail. Connection loss is a
different event and has its own path, which does fail everything in flight.

A frame the router cannot parse or act on — not JSON, not an object, a `res` head whose `status`
or `headers` have the wrong shape, a `res_data` body that is not base64 — is answered with
`{"type": "error", "code": "bad_frame", "id": …}` and the connection stays up (#265). Tearing the
connection down on a malformed frame charges a buggy agent's typo to its host as an outage.

What a `res` head may *name* is bounded too (#960), because the router relays it through two layers
that each reject part of it: `status` is an integer **200–599** (h11 accepts 200–999 and uvicorn looks
the reason phrase up in a table covering 100–599), a header **name** is RFC 9110's token production, and
a header **value** is printable ASCII plus HTAB — httpx encodes header values as ASCII, so a non-ASCII
value raises `UnicodeEncodeError` inside the transport, and h11 refuses a value carrying CR or LF. The
fault is refused here, where it costs one frame, rather than there, where it costs a response that dies
after its status line. The `hello` frame is held to the same rule as frames on the receive loop: a hello
that is not JSON, or is JSON but not an object, closes with `1008` instead of raising out of the handler
before any cleanup exists to charge it to anything (#960).

The agent's side of that rule is the same shape (#960): a `req` frame whose id is not an integer, naming a
verb outside `GET POST PUT PATCH DELETE HEAD OPTIONS`, or naming anything other than a *relative* engine
path is answered with `{"type": "error", "code": "bad_request_frame", "id": …}` and the connection
stays up. The path rule is not decoration — the agent builds its client with `base_url=ENGINE_URL`, and
httpx lets an absolute URL replace that base, so a frame naming `http://169.254.169.254/...` would be
dialled on the operator's host instead of their engine. Bodies travel in `MAX_BODY_CHUNK_BYTES` pieces
in **both** directions: the router frames requests that way, and the agent now frames answers the same
way, so an answer chunk is never large enough to push a frame past `MAX_MESSAGE_BYTES` and take the
whole multiplexed tunnel down. The agent validates the rest of what arrives on the same terms (#960): a
frame that is not JSON, is not an object, carries no integer `id` on `req_data`, `req` or `cancel`, or
holds a `data` field that is not base64 is answered `bad_frame`; a request body past
`MAX_REQUEST_BODY_BYTES` is refused and dropped as `body_too_large`; and beyond `MAX_OPEN_REQUESTS` open
requests the agent refuses with `too_many_requests` rather than holding one buffer per id. Open means
held, so a request whose body has arrived and is waiting on the engine counts too: counting only the
buffers left a peer whose engine never answered free to open work forever. One id is one request, so a
`req` reusing an id that is still open — accumulating a body, or answering — is refused as
`bad_request_frame`: accepting it re-opened work the ceiling had already counted, and the next `fin`
overwrote the live task so neither the ceiling nor `cancel` could reach the work still running. A frame
naming a request the agent never opened is logged and unanswered, mirroring this side's
`tunnel_frame_unattributed` rule.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MB cap (§4)
HEARTBEAT_INTERVAL_S = 15.0
OFFLINE_TIMEOUT_S = 45.0  # mark offline after this much silence (§4)

#: How much of a self-reported build string is kept. The frame is capped at 16 MB and this value is
#: rendered into a page, so the reader of the frame does not decide how wide the card gets (#626).
AGENT_BUILD_FIELD_MAX = 80

# Request bodies travel as a run of `req_data` frames, each carrying at most this many
# raw bytes. Base64 inflates a body to 4/3 its size inside a JSON frame, so a single
# frame would cap a tunneled request body at ~12 MB — and blowing past MAX_MESSAGE_BYTES
# drops the whole WebSocket, killing every other request multiplexed on it. Chunking
# keeps each frame far below the cap and makes the body limit a router setting instead.
MAX_BODY_CHUNK_BYTES = 4 * 1024 * 1024

# Hop-by-hop headers that must not be forwarded across the tunnel.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}

# What `filter_headers` actually drops: the hop-by-hop set, plus the caller's cookies (#950).
# Kept separate from `HOP_BY_HOP` because a cookie is not hop-by-hop — RFC-wise it travels
# end-to-end — and calling it that would make the set lie about what it is. It is dropped for the
# same reason `authorization` is dropped on the direct hop: the frame is read by whoever runs the
# agent, and on a shared server that is another tenant, while a session cookie in it replays against
# `/admin`. The router also strips it before the request is built; this is the second gate, so a door
# that frames a request without going through `_forward_headers` cannot put it back.
CROSS_TUNNEL_DROP = HOP_BY_HOP | {"cookie"}


def encode(msg: dict) -> str:
    return json.dumps(msg)


def decode(raw: str | bytes) -> Any:
    """Parse one tunnel frame.

    `json.loads` can hand back any JSON value, and this module's annotation used to claim `dict` —
    which let `tunnel/endpoint.py` treat every frame as an object and let the type checker mark its
    shape check as dead code. `{"type": ...}` is the contract, but a peer decides what arrives, so
    the reader validates (#265) and the return type says so.
    """
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw)


@dataclass(frozen=True)
class AgentBuild:
    """What a tunnel agent said it is running, as the router remembers it (#626).

    **Reported, not verified.** The tunnel host writes this frame about itself, so the value is evidence
    of what that machine *claims* — the maintainer's ruling names the distinction: the router's own build
    stamp is written by the builder and may decide something, this one may decide nothing. It is kept on
    the connection for an operator's server card and is read by nothing in routing or admission; the
    field is `None` on a connection whose agent pre-dates the field, which is a different fact from an
    agent that reported `unknown`.
    """

    source: str = "unknown"
    version: str | None = None
    commit: str | None = None
    image_version: str | None = None

    @property
    def display(self) -> str:
        """The most specific thing the agent named: its published tag, else its commit."""
        return self.image_version or self.commit or "unknown"

    def as_log(self) -> str:
        """Compact form for the `tunnel_connected` record, so a deploy can be grepped by build."""
        return f"{self.source}:{self.display}"


def _reported(value: object) -> str | None:
    """One reported build field kept as text or dropped: trimmed, and bounded in length.

    A peer decides what arrives (#265's rule for every frame), and this particular value is rendered
    into a page — so a non-string is dropped rather than `str()`ed into something that looks like a
    commit, and anything longer than a build string can be is not a build string.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:AGENT_BUILD_FIELD_MAX] if text else None


def parse_agent_build(hello: dict[str, Any]) -> AgentBuild:
    """The build an agent reported in its `hello`, or an honest `unknown` for a frame that says nothing.

    Never raises, and never fails a connection: a stale agent that sends no `agent_build`, a frame whose
    payload is a string instead of an object, and an agent reporting a shape this router has not seen all
    arrive as the same thing — the card shows `unknown`, the tunnel works. That tolerance is the point:
    the field is an addition to an unversioned frame, so the read has to be optional in both directions
    (#626).
    """
    reported = hello.get("agent_build")
    payload = reported if isinstance(reported, dict) else {}
    return AgentBuild(
        # An unrecognised source is kept rather than folded into `unknown`: a newer agent naming a new
        # source is telling the operator something true about itself, and "not a source this router
        # knows" is not the same claim as "nothing knows".
        source=_reported(payload.get("source")) or "unknown",
        version=_reported(hello.get("agent_version")),
        commit=_reported(payload.get("commit")),
        image_version=_reported(payload.get("image_version")),
    )


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


def filter_headers(headers: list[list[str]]) -> list[tuple[str, str]]:
    """Drop hop-by-hop headers and the caller's cookies when forwarding across the tunnel."""
    return [(k, v) for k, v in headers if k.lower() not in CROSS_TUNNEL_DROP]
