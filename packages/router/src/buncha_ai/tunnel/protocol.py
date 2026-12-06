"""Tunnel wire protocol — all-JSON framing (§4, decision D1).

Message types: hello / welcome / ping / pong / req / req_data / res / res_data /
cancel / error. Binary payloads are base64-encoded inside JSON, and a body of any size
travels as a run of `req_data` / `res_data` frames with `fin` set on the last one.
A binary-framing upgrade path is reserved via the protocol version field.

An `error` frame is about one request: it carries the `id` of the request it refers to, and the
router fails only that request (#263). A frame with no id, or an id this connection never issued,
fails nothing — it is logged as `tunnel_error_frame_unattributed` and the connection carries on,
because such a frame says nothing about a request the router can fail. Connection loss is a
different event and has its own path, which does fail everything in flight.

A frame the router cannot parse or act on — not JSON, not an object, a `res` head whose `status`
or `headers` have the wrong shape, a `res_data` body that is not base64 — is answered with
`{"type": "error", "code": "bad_frame", "id": …}` and the connection stays up (#265). Tearing the
connection down on a malformed frame charges a buggy agent's typo to its host as an outage.
"""
from __future__ import annotations

import base64
import json
from typing import Any

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MB cap (§4)
HEARTBEAT_INTERVAL_S = 15.0
OFFLINE_TIMEOUT_S = 45.0  # mark offline after this much silence (§4)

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


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


def filter_headers(headers: list[list[str]]) -> list[tuple[str, str]]:
    """Drop hop-by-hop headers when forwarding across the tunnel."""
    return [(k, v) for k, v in headers if k.lower() not in HOP_BY_HOP]
