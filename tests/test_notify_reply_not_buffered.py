"""#1003: an alert delivery asks for the target's status line and takes nothing else.

Both outbound notification paths used `client.post`, httpx's *buffered* call: it reads the target's
entire response body into RAM before the caller sees a status line. Neither path reads that body — the
code, the reason phrase and the request URL are the whole requirement — so a webhook or Gotify server
answering an alert with 32 MB cost the router 32 MB it never looked at, in the one process that serves
everybody else, against an address the account supplied itself. #949's `read_bounded` does not cover
this path (`proxy/body_limit.py` is the engine-reading traffic), and a ceiling would be the wrong shape
anyway: the honest bound on a read nobody performs is zero bytes.

Both now `client.stream(...)` the POST and hang up at the head. What has to stay true while nothing is
read is what these tests pin, in this order:

* **nothing of the reply is pulled** on either path — a streaming response body whose byte counter is
  still at zero after the delivery returned is the measurement, and it is deterministic in a way a
  `tracemalloc` peak is not;
* a delivery that succeeded still reports success, including the *Send a test* button, which must not
  turn "no exception" into "sent" (#390's rule) nor lose its green answer over a large reply;
* a `4xx` is still reported with its code, and its target redacted the way each path redacts it —
  a Discord webhook's path *is* the credential (#274), so the failure text matters as much as the body;
* the request the target receives is unchanged: same URL, same JSON body, Gotify's token still a header
  and never in the URL;
* a target that never answers still fails inside the delivery timeout — streaming must not have turned
  a dead endpoint into a delivery that hangs past its patience.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from buncha_ai.engine_keys import encrypt_credential
from buncha_ai.models import NotifyChannel
from buncha_ai.notify import channels as ch
from buncha_ai.notify.events import ServerStatusChanged
from buncha_ai.notify.providers import send_gotify_message

# Loopback, port 9 (discard): resolvable without DNS, nothing listens, so a send that escapes the mock
# transport fails in microseconds rather than dialling somebody's real webhook.
GOTIFY_TARGET = "http://127.0.0.1:9"
WEBHOOK = "http://127.0.0.1:9/api/webhooks/1234567890/a-very-secret-token"

# The size #1003 measured against a live target: 32 MiB asked, ~36 MB traced, +73 MB RSS.
CHUNK_BYTES = 1024 * 1024
CHUNKS = 32
TOTAL_BYTES = CHUNK_BYTES * CHUNKS


def _event() -> ServerStatusChanged:
    return ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                               new_status="offline")


def _row(*, provider: str, target: str, token: str = "") -> NotifyChannel:
    """A channel row, built the way `deliver` reads it: the secret in its encrypted column."""
    return NotifyChannel(id=1, user_id=1, provider=provider, label="l",
                         target_enc=encrypt_credential(target),
                         token_enc=encrypt_credential(token) if token else None,
                         created_at=datetime.now(UTC))


def _answers(status: int = 200) -> tuple[httpx.MockTransport, dict, list[httpx.Request]]:
    """A target that answers `status` with a huge chunked body, and counts what the caller pulled.

    The counter lives inside the body generator, so it advances only when somebody reads — which is the
    whole measurement. A buffered `client.post` walks it to the end; a streamed call never starts it.
    """
    pulled = {"bytes": 0, "chunks": 0}
    seen: list[httpx.Request] = []

    async def body():
        for _ in range(CHUNKS):
            pulled["bytes"] += CHUNK_BYTES
            pulled["chunks"] += 1
            yield b"x" * CHUNK_BYTES

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, content=body())

    return httpx.MockTransport(handler), pulled, seen


# --------------------------------------------------------------------------- nothing is read
def test_the_gotify_delivery_pulls_no_bytes_of_the_reply() -> None:
    transport, pulled, _seen = _answers()

    asyncio.run(send_gotify_message(GOTIFY_TARGET, "app-token-abc", _event(),
                                    priority=5, transport=transport, timeout_s=5))

    assert pulled == {"bytes": 0, "chunks": 0}, (
        f"the router read {pulled['bytes']:,} bytes of a reply it never looks at"
    )


def test_the_discord_delivery_pulls_no_bytes_of_the_reply() -> None:
    transport, pulled, _seen = _answers()

    delivered = asyncio.run(ch.deliver(_row(provider="discord", target=WEBHOOK), _event(),
                                       transport=transport, timeout_s=5))

    assert delivered is True
    assert pulled == {"bytes": 0, "chunks": 0}, (
        f"the router read {pulled['bytes']:,} bytes of a reply it never looks at"
    )


def test_the_test_button_still_reports_sent_over_a_huge_reply() -> None:
    """#390's rule survives the change: a green button means the endpoint answered 2xx.

    The button goes through the same `deliver` a real event does, so it has to keep saying `sent`
    without having needed the reply — otherwise streaming would read as a delivery that was skipped.
    """
    transport, pulled, _seen = _answers()

    outcome, detail = asyncio.run(ch.test_channel(
        _row(provider="discord", target=WEBHOOK), transport=transport))

    assert outcome == "sent", detail
    assert pulled["bytes"] == 0


# --------------------------------------------------------------------------- a failure is still reported
def test_a_gotify_4xx_is_still_reported_without_reading_the_error_body() -> None:
    transport, pulled, _seen = _answers(status=401)

    with pytest.raises(httpx.HTTPStatusError) as caught:
        asyncio.run(send_gotify_message(GOTIFY_TARGET, "app-token-abc", _event(),
                                        priority=5, transport=transport, timeout_s=5))

    message = str(caught.value)
    assert "401" in message, message
    assert "127.0.0.1" in message, "which host failed is still worth knowing"
    assert "app-token-abc" not in message, "#274: a credential in the text the bus logs verbatim"
    assert caught.value.response.status_code == 401
    assert pulled["bytes"] == 0


def test_a_discord_4xx_names_the_code_and_masks_the_webhook_token() -> None:
    """The failure text is the thing an operator reads, and a Discord URL's path *is* the secret (#274).

    Streaming must not cost the masking: `masked_target` replaces the path, so the webhook token this
    URL carries appears nowhere in the message the Notifications panel and the log both show.
    """
    transport, pulled, _seen = _answers(status=404)

    with pytest.raises(httpx.HTTPStatusError) as caught:
        asyncio.run(ch.deliver(_row(provider="discord", target=WEBHOOK), _event(),
                               transport=transport, timeout_s=5))

    message = str(caught.value)
    assert "404" in message, message
    assert "a-very-secret-token" not in message, message
    assert "127.0.0.1" in message, "which host failed is still worth knowing"
    assert pulled["bytes"] == 0


# --------------------------------------------------------------------------- the request is unchanged
def test_the_request_the_target_receives_is_unchanged_by_streaming() -> None:
    """Same URL, same JSON body, token in its header — the change is on the read side only.

    #683 extracted one `send_gotify_message` precisely so the settings channel and an account's own
    channel cannot drift into two request shapes; this is the guard that streaming did not open one.
    """
    transport, pulled, seen = _answers()

    asyncio.run(send_gotify_message(GOTIFY_TARGET, "app-token-abc", _event(),
                                    priority=7, transport=transport, timeout_s=5))

    assert len(seen) == 1
    assert str(seen[0].url) == "http://127.0.0.1:9/message"
    assert seen[0].headers["X-Gotify-Key"] == "app-token-abc"
    assert "app-token-abc" not in str(seen[0].url)
    payload = json.loads(seen[0].content)
    assert payload["priority"] == 7
    assert "gpu1" in payload["message"]
    assert pulled["bytes"] == 0


def test_a_dead_target_still_fails_inside_the_delivery_timeout() -> None:
    """Streaming must not have turned a silent endpoint into a delivery that hangs.

    A mock transport cannot show this: httpx's timeouts bind inside its own transport, so a handler that
    never returns would simply block forever here. The target is a real loopback listener that accepts
    the request and answers nothing, which is what a wedded Gotify container actually looks like.
    """
    async def main() -> None:
        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf += chunk
            # Answer nothing — that is the whole target. Waiting on the socket rather than on an Event
            # is deliberate: this read returns `b""` when the caller gives up, so the handler ends and
            # `wait_closed()` returns instead of holding the test open forever.
            await reader.read(4096)
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        host, port = server.sockets[0].getsockname()[:2]
        try:
            with pytest.raises(httpx.TimeoutException):
                await send_gotify_message(f"http://{host}:{port}", "app-token-abc", _event(),
                                          priority=5, timeout_s=0.2)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(main())
