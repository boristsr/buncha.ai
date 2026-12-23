"""llama-swap (#1032): a gateway that fronts several single-model machines behind one endpoint.

llama-swap keeps one member loaded and swaps it on a schedule or on demand, so the endpoint an
operator registers is **not** the machine that answers. That breaks the read #501 built for a
llama.cpp server: ``/props`` describes whatever happens to be loaded right now, and a menu read from
it would be attached to every model the gateway lists — a level that works for the resident model and
raises on the next one, advertised for both. #501's wrong-model risk, in its worst shape, because the
gateway has several models and the router cannot see which one the props belong to.

What the gateway does publish per model is on the OpenAI listing entry: it namespaces its own block
as ``meta.llamaswap`` and forwards the effort table there, because reading a listing costs no model
load. That is what pi-llama-cpp reads, and it is what #980's research found this router was missing —
``grep -rn 'llama[-_]swap' packages/router/src`` was zero hits, so such a gateway was fingerprinted by
whatever it happened to answer and its effort table was never read.

Two things this adapter therefore does, and one it deliberately does not:

* **claim the family from the gateway's own namespace on the listing entry**, ahead of llama.cpp's
  ``/props`` claim (priority 45 vs 50). A gateway that proxies an ``llama-server`` may well answer
  ``/props``, and letting that claim land first would fingerprint the gateway as a llama.cpp server
  and enrich every model from the props of the one model loaded at that moment;
* **read the levels from the same listing body**, through #501's normalizer, and hand them to
  discovery as ``template_caps``. Storage and precedence stay #502's (`reasoning_for_cycle`): a
  gateway's menu is written as ``engine-read`` and never over an operator's declaration;
* **state no route knowledge and infer no residency.** What a gateway mounts is its own routing, and
  what is resident in the member behind it belongs to that member, whose family the router cannot
  see from this endpoint. Both are statements, not silence — #329's scope 5 for llama.cpp is the same
  argument about a launch flag, and #333's scope 4 wants the side where nothing is imagined. A
  measurement on a real gateway host is what would move either, and none has been made.
"""
from __future__ import annotations

from ...models import EngineType
from .base import EngineAdapter, Match, ProbeCache, RouteKnowledge, normalize_template_caps, register

# The gateway's own namespace on a `/v1/models` entry. One spelling, because it is the engine's word
# rather than the router's: pi-llama-cpp reads `meta.llamaswap`, and accepting a second spelling would
# be inventing an engine that has not been seen. A gateway that publishes no such block is not this
# family — it is whatever its other answers say, which is the state before this adapter existed.
GATEWAY_META_KEY = "llamaswap"


def gateway_meta(entry: object) -> dict | None:
    """The gateway's namespaced block on one listing entry, or None when the entry has none.

    Tolerant the way every other engine read is: a `meta` that is not an object, or a block that is
    not an object, means this router cannot read that engine — not that it said nothing.
    """
    if not isinstance(entry, dict):
        return None
    meta = entry.get("meta")
    if not isinstance(meta, dict):
        return None
    block = meta.get(GATEWAY_META_KEY)
    return block if isinstance(block, dict) else None


def gateway_template_caps(entry: object) -> dict | None:
    """#501's template shape, assembled from what the gateway forwarded on this entry.

    The level keys keep the gateway's spelling because that is llama.cpp's spelling too —
    `normalize_template_caps` is the router's one tolerant reader of this object, and it dedupes,
    drops non-strings and preserves order, which is the answer (#502: the order is the menu).

    `supports_reasoning` is the gateway's name for what llama.cpp calls `supports_reasoning_effort`
    on `/props`. It is **mapped**, not passed through, because the router's vocabulary is the one
    `normalize_template_caps` recognizes: a key nobody reads is a key that stores nothing. It is read
    from the entry as well as from the block, because the gateway publishes the boolean beside the
    block rather than only inside it.

    None means this entry said nothing about thinking levels — a model the gateway lists without an
    effort table. Discovery then leaves any stored blob alone (#502: absence is *nothing learned*),
    which is why a gateway that reports levels for one model and not another cannot clear the other's.
    """
    block = gateway_meta(entry)
    if block is None or not isinstance(entry, dict):
        return None
    raw: dict[str, object] = {}
    supports = entry.get("supports_reasoning")
    if not isinstance(supports, bool):
        supports = block.get("supports_reasoning")
    if isinstance(supports, bool):
        raw["supports_reasoning_effort"] = supports
    for key in ("reasoning_effort_levels", "reasoning_effort_rejected"):
        value = block.get(key)
        if isinstance(value, list):
            raw[key] = value
    caps = normalize_template_caps(raw)
    return caps or None


@register
class LlamaSwapAdapter(EngineAdapter):
    engine = EngineType.llama_swap
    # Before llama.cpp (50): a gateway in front of an `llama-server` can answer `/props` for whatever
    # it has loaded, and that claim would both fingerprint the endpoint as a llama.cpp server and
    # enrich every listed model from one model's props. The gateway's own namespace is the more
    # specific fact about this endpoint, so it goes first — the same reasoning that puts Strata's
    # combined `/health` before llama.cpp's `/props` (#139's chain reproduction).
    priority = 45
    # No `owned_by` hint: no measured gateway labels its entries with this name, and a hint invented
    # here would match nothing while implying a fact about the engine's own listing. Parakeet (#523)
    # states the same position for the opposite reason — that engine has no listing to carry a hint.
    route_knowledge = RouteKnowledge(reason=(
        "a gateway forwards each route to whichever member is resident, so an answer it gives about a "
        "route is a fact about this endpoint and one member at one moment, never about the family "
        "behind it (#329's scope 5, the argument llama.cpp ships no band on); nothing has been "
        "measured on a gateway host, so no band could name a machine, version and date"
    ))
    # False is the statement that nothing may be inferred (#375's ruling, comment 13394). The residency
    # fact here is real but belongs to the member behind the gateway, whose family and memory this
    # endpoint does not report; guessing it would let #333's swap guard refuse a load that evicts
    # nothing, or allow one that does.
    infers_residency = False

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        """The gateway's own block on any advertised entry is the claim, and it costs no request.

        `model_entries` is the body discovery already read, so this identifies the family without
        asking the gateway anything — which matters because this is the one engine whose probes are
        not free: an endpoint that loads a model to answer a question about it changes what it was
        asked about.

        A version is taken from the block when the gateway publishes one. Nothing in this fleet has
        been measured publishing it, so the usual answer is None, and #329's rule then keeps the
        battery asking this gateway every route rather than scoping a band to a build nobody saw.
        """
        metas = [gateway_meta(entry) for entry in model_entries]
        if not any(block is not None for block in metas):
            return None
        for block in metas:
            if block is None:
                continue
            version = block.get("version")
            if isinstance(version, (str, int)) and str(version).strip():
                return Match(str(version).strip())
        return Match()

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        """The effort table the gateway forwarded per entry, as #501's `template_caps`.

        Reads the listing body through the cycle's `ProbeCache`, so within one fingerprint cycle this
        is the same GET discovery already made rather than a second request to an endpoint whose
        answers can cost a model load.

        Context length and capabilities are returned as *nothing*: a gateway's window is the member's,
        and the entry already carries what the gateway is willing to say about it. Discovery writes
        only what a cycle observed (#218), so omitting them here cannot erase an earlier read.
        """
        data = await probe.json("/v1/models")
        entries = data.get("data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return {}
        out: dict[str, dict] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            caps = gateway_template_caps(entry)
            if caps is None:
                continue
            out[str(entry["id"])] = {"context_length": None, "capabilities": {}, "template_caps": caps}
        return out or None
