"""#434's lever read in one place: does this request go upstream as a stream?

The ruling is two comments and they answer different questions. 23210 put the lever on the **server**
("make it a server flag, and enable it for now") and made the caller invisible: a `stream: false` request
goes upstream as `stream: true`, comes back as one JSON body, and the client cannot tell which happened.
23215 settled what "default on" means: on for the engine families the router has probed, off for families
nobody has measured, with the per-server flag overriding the family's statement **both ways**.

That combination needs three values, not one boolean, which is why `Server.stream_to_upstream` is nullable:

| stored | meaning |
|---|---|
| `None` | the engine family's statement decides — on only for a family a probe measured |
| `True` | the operator's override, on even for a family nobody has measured |
| `False` | the operator's override, off even where the family's default is on |

Every other module asks this file rather than reading the column, so the three-valued rule cannot be
re-derived differently by the proxy, the admin API and the page. `stream_to_upstream_state` returns the
verdict beside the sentence naming where it came from, because #255's rule is that an inferred behaviour
an operator cannot see is indistinguishable from a bug.

The door is part of the answer too: reassembly is only defined for the two OpenAI generation routes
(`reassemble.REASSEMBLABLE`), so a flag that is on says nothing about `/v1/responses` or `/v1/messages`,
whose streams are documents this router would have to invent a mapping for.
"""
from __future__ import annotations

from ..models import Server
from .engines.base import adapter_for
from .reassemble import reassemblable


def family_statement(engine_type: str | None) -> tuple[bool, str | None]:
    """What the engine family ships: its default, and the probe that earned it.

    An unknown or not-yet-fingerprinted family gets `(False, None)` — the conservative side of ruling
    23215, and the reason a freshly registered host never reaches the mechanism on its own.
    """
    adapter = adapter_for(engine_type)
    if adapter is None:
        return False, None
    return adapter.stream_to_upstream_default, adapter.stream_to_upstream_evidence


def stream_to_upstream_enabled(server: Server) -> bool:
    """The lever's value for this server: the operator's flag if they set one, else the family's."""
    if server.stream_to_upstream is not None:
        return server.stream_to_upstream
    return family_statement(server.engine_type)[0]


def stream_upstream_for(server: Server, path: str) -> bool:
    """Whether a non-streamed request on `path` should be answered from a streamed engine answer.

    Both halves have to hold: the lever on for this machine, and a door whose chunk→body mapping exists.
    """
    return reassemblable(path) and stream_to_upstream_enabled(server)


def stream_to_upstream_state(server: Server) -> tuple[bool, str]:
    """The verdict, and the clause saying whose it is.

    Three readings and no more: the operator's setting, the family's measured default with the evidence
    that earned it, or the family's unprobed default stated as an absence rather than as a failure. The
    clause deliberately does not repeat the verdict: every reader of this pair gets
    `stream_to_upstream_effective` beside it, and the settings card renders the two as
    `On — your setting.` / `Off — the vllm family has not been probed for reassembled usage yet.`, which
    a leading "off:" would turn into "Off — off: …".
    """
    if server.stream_to_upstream is not None:
        return server.stream_to_upstream, "your setting"
    default, evidence = family_statement(server.engine_type)
    if default:
        return True, f"your engine family's measured default: {evidence or 'no evidence recorded'}"
    if server.engine_type is None:
        return False, "this engine has not been fingerprinted yet, so no family default applies"
    return False, f"the {server.engine_type} family has not been probed for reassembled usage yet"
