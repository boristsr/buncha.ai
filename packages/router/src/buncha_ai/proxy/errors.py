"""Error envelopes for router-generated errors (§7).

Two renderings: the OpenAI shape keeps OpenAI SDKs working without special-casing the
router; the Anthropic shape (#163 Phase 7, docs/anthropic.md §7) is what the Messages door
answers with. Upstream errors are passed through unchanged elsewhere.
"""
from __future__ import annotations

import httpx
from fastapi import Response
from fastapi.responses import JSONResponse


def openai_error(
    status: int,
    message: str,
    err_type: str,
    code: str | None = None,
    param: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = {"error": {"message": message, "type": err_type, "param": param, "code": code}}
    return JSONResponse(body, status_code=status, headers=headers)


# docs/anthropic.md §7 table, keyed by the status a router condition raises with (the
# conditions are raised protocol-agnostically; the door the request arrived at decides the
# rendering). A router 503 is "busy now, retry later" on both wires: model_unavailable,
# model_warming and model_swap_cooldown (#333, the router declining to swap a single-model machine)
# become this wire's 529 overloaded_error, Retry-After riding along.
_ANTHROPIC_BY_STATUS: dict[int, tuple[int, str]] = {
    400: (400, "invalid_request_error"),
    401: (401, "authentication_error"),
    403: (403, "permission_error"),
    404: (404, "not_found_error"),
    413: (413, "request_too_large"),
    429: (429, "rate_limit_error"),
    503: (529, "overloaded_error"),
}


def fmt_cap(limit: int) -> str:
    """The cap in the unit a reader reads it in: MB at or above 1 MB, KB below it (§7).

    Shared by the HTTP body cap and the realtime frame cap (#271) because the two surfaces enforce
    the *same* setting, `max_request_body_bytes`, and a client that is told two different ceilings by
    two different doors has nowhere to go. Both caps are whole-MiB settings at their documented
    bounds, but `max_request_body_bytes` can be set lower from the environment, and a message that
    rounds a 4 KiB limit up to "1 MB" tells the client a ceiling three orders of magnitude larger
    than the one it hit.
    """
    if limit >= 1_048_576:
        return f"{max(1, limit // 1_048_576)} MB"
    return f"{max(1, limit // 1024)} KB"


class OpenAIAPIError(Exception):
    """Raised inside routing to short-circuit with an OpenAI-format response."""

    def __init__(self, status: int, message: str, err_type: str,
                 code: str | None = None, param: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.err_type = err_type
        self.code = code
        self.param = param
        self.headers = headers

    def to_response(self) -> Response:
        return openai_error(self.status, self.message, self.err_type,
                            self.code, self.param, self.headers)

    def to_anthropic_response(self) -> Response:
        """The Anthropic door's rendering of the same condition (§7). The wire's error
        vocabulary is status-driven and canonical — `code`/`param` have no slot in it, the
        message text carries the detail. Any router 5xx outside the overload mapping
        collapses to 500 api_error; any unmapped 4xx to 400 invalid_request_error."""
        status, err_type = _ANTHROPIC_BY_STATUS.get(
            self.status,
            (500, "api_error") if self.status >= 500 else (400, "invalid_request_error"))
        return JSONResponse({"type": "error", "error": {"type": err_type, "message": self.message}},
                            status_code=status, headers=self.headers)


class ChainHolderUnavailable(OpenAIAPIError):
    """§6.8's answer when the machine holding a `previous_response_id` chain cannot serve this turn.

    Raised instead of plain `OpenAIAPIError` for exactly the refusals where the holder is the problem
    and not the request: the machine is offline or disabled, its owner's account is parked (#292), or
    #99's availability mode now blocks the chain's model on it. Those three share one property SPEC-C1
    needs (#355) — *this machine cannot take this turn at all* — which is a different condition from
    the two the same function raises: a key that does not own the chain (400) and a host that refuses
    the request's capability (400). Both of those stay plain, because re-homing them would change a
    refusal the caller was told the reason for.

    `cause` names which of the three it was, in `proxy/admission`'s vocabulary (`offline`,
    `owner_parked`, `availability`), so the acting decision and the ledger column that says why a
    chain moved are written from one reading rather than re-derived from the status code afterwards —
    `sticky_target_unavailable` alone cannot tell a box being rebooted from an account being parked,
    and those two fixes are nothing alike.
    """

    def __init__(self, status: int, message: str, err_type: str, *, cause: str,
                 code: str | None = None, param: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(status, message, err_type, code=code, param=param, headers=headers)
        self.cause = cause


class QueueDepthRefusal(OpenAIAPIError):
    """A `503 queue_full` raised by one of the two depth bounds, naming which one spoke (#642).

    Both bounds answer with the caller's existing code — #393 comment 13464 ruled the class down to the
    one refusal a client knows — so the code cannot say **what was full**, and the two answers want
    different remedies from different people: the fleet's line needs capacity, #342's per-credential
    share needs that key's `waiting_bound` lifted. The raise site already knows which `if` fired, so the
    bound rides here rather than being re-derived from a status code nobody can read it from.

    It also carries the ruling about the hint, which is why it is a subclass rather than one more
    `headers` argument at a call site: a caller refused by *its own* share is not waiting on a drain, so
    `Retry-After` is absent on that path (#642), while the fleet bound keeps #362's estimate. `headers`
    is what makes that visible on the wire — `None` renders no header at all — and `bound` is what makes
    it visible afterwards on the ledger row (`RequestLog.queue_bound`), which the routing walk passes to
    `_record_refusal` rather than guessing from the message wording.

    `bound` is `models.QUEUE_BOUND_FLEET` or `models.QUEUE_BOUND_PER_KEY`. Nothing outside the two depth
    checks raises this: #314's hop reads `exc.code`, not this type, so a hop stays a hop, and the
    realtime door's per-frame refusal inherits the header decision from the scheduler unchanged.
    """

    def __init__(self, status: int, message: str, err_type: str, *, bound: str,
                 code: str | None = None, param: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(status, message, err_type, code=code, param=param, headers=headers)
        self.bound = bound


def request_timeout_refusal(patience_s: float) -> OpenAIAPIError:
    """The caller's answer when **its own** ceiling ran out (#616 option A, ruling 23139).

    504, because a wait ended without an answer — the same reason `queue_timeout` and
    `upstream_timeout` are 504 — and a code of its own, which is the whole point of the ruling: a
    request cut short by the ceiling must not be reported as `upstream_timeout`, because that names the
    engine's window and blames a machine that was still working. Nothing failed here. The router decided
    this caller had waited long enough across the queue and its attempts together, and said so.

    `patience_s` is the ceiling **this** request was held to, read when its clock was taken rather than
    off `get_settings()` when the answer is rendered. #432 ruled that the figure a caller is told is the
    one their own request was held to, and the setting is runtime-editable: an operator who lowers it
    halfway through must not be quoted the new number against a wait that ran on the old one.

    No `Retry-After`, deliberately, and it is the same rule #642 and #805 apply to the other refusals:
    a hint has to be the clock that is blocking the caller. A retry here is not behind a drain it can
    wait out — it joins the line at the back and pays fresh (SPEC-Q1's single order, the ruling that
    closed #805) — so after a wait of this length the honest absence beats a number that invites
    #338's arithmetic. What the caller *can* act on is in the message: the ceiling is a setting, and
    the client's own timeout is shorter by rights.
    """
    return OpenAIAPIError(
        504,
        f"This request's own patience of {patience_s:g} s ran out before any server began its answer, "
        "and the router ended the wait. That ceiling covers the request's queue wait and every engine "
        "attempt together, so it is the router's patience and not a machine's failure: raise "
        "`request_timeout_s` for a longer one, or set your client's own timeout below it. No "
        "Retry-After is sent, because a retry joins the queue again at the back and pays the wait fresh.",
        "server_error", code="request_timeout",
    )


def stream_failure_message(exc: BaseException) -> str:
    """What a **caller** is told when a stream died after its response had begun (#613, #650).

    Two doors say this sentence. The relayed `/v1/chat/completions` stream ends with the terminal
    `data:` frame `proxy.wire._sse_error_event` builds, and a realtime turn that dies after its first
    delta closes with the `error` event `proxy.realtime` sends. Both interpolated the exception, and a
    tunnel's mid-stream failure is `httpx.ReadError("tunnel body failed for server 12: tunnel error
    engine_gone: mid-stream")` — an internal server id and the agent's own wording on a caller-facing
    surface, which #206 rules out and #289 rules out again for a tunnel engine's address. #613 swept
    the 502 envelope and stopped there, because a stream that dies mid-flight has no status line left
    to change: its answer is this sentence, not a body. The realtime half is not hypothetical — that
    fixture's engine, killed mid-stream, was measured handing its caller
    `Upstream stream failed: peer closed connection without sending complete message body (incomplete
    chunked read)`.

    The kind is read off the type of the exception the transport raised, because #264 put every
    tunnel failure on httpx's vocabulary: the kind is readable without asking the transport what it
    wants to say. There are two rungs, not a rung per failure. Everything that can fail *before* an
    answer — `ConnectError`, `ConnectTimeout`, `PoolTimeout` — is refused by
    `_transport_failure_error`, which words them as pre-answer failures and is the right place for
    that wording; by the time a door can reach this function the engine has begun answering, and a
    tunnel's link death arrives here as `ReadError` (`tunnel/transport.py`, pinned by
    `test_a_tunnel_body_that_dies_mid_flight_is_a_read_error`). So a `ConnectError` reaching here
    would mean the same one fact as anything else, which is the fallback.

    No window figure is quoted: this is #432's rule as `_transport_failure_error` restates it — the
    windows are runtime-editable and are not carried on a transport failure, so an unnamed window is
    honest where a wrong one would not be.

    What a caller is *not* told is not what an operator loses: the reason rides the log line the door
    writes beside this (`engine_stream_died`), which #206 does not constrain.
    """
    if isinstance(exc, httpx.ReadTimeout):
        return "the engine stopped answering mid-stream, inside the router's read window"
    return "the connection to the engine failed mid-stream"
