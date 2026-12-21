---
name: Debug a routing or capability problem on a live buncha.ai router
description: The investigation order for a routing, capability or refusal problem on a running router — fully qualified model first, then the virtual model, so the reader learns whether the fault is in the backing engine or in the virtual-profile layer
---

## Overview

Use this skill when an operator or an agent reports that a request **did not behave** on a live
router: a model refused, a server never saw traffic, a capability answer looked wrong, a queue
behaved unexpectedly. The router's behaviour lives in three layers — the backing engine, the
server's advertisement of itself, and the virtual-profile layer on top — and a report that does
not say **which layer** the fault is in sends the investigation to the wrong one first.

## Step one: fully qualified model, then virtual model

**Investigate whether the problem happens on the fully qualified model or only on the virtual
model.** The maintainer ruled this the first step of any routing or capability analysis
(#735, feedback of 2026-12-11, verbatim):

> Make sure that the LLM router debugging skill says to investigate whether it's happening on
> fully qualified models or only virtual models when doing analysis and debugging.

Do it in this order, because the order is the diagnosis:

1. **Send the same request to the fully qualified model id** — the real model id on the backing
   server, the one carrying that server's name as its prefix. If it fails too, the fault is in the
   **backing engine or the server's own advertisement**: route matrix, capability tags, residency,
   load. The virtual-profile layer is exonerated; do not spend time there.
2. **Then send it to the virtual model id** — the profile that lists other servers' models (the
   product's word is *virtual profile*). If the fully qualified id worked and the virtual id does
   not, the fault is in the **virtual-profile layer**: the profile's model list, its defaults, or
   how the profile's routing resolves to the backing servers.

A report that says "model X failed" without naming which id X was has not told you which layer to
open. Ask, or run both.

## Where the evidence lives

- **The requestlog and Analytics.** The ledger row for a request records the admission verdict and,
  for a refusal, *why nothing could serve it* as `server_id:reason` pairs — the reason vocabulary
  (`not_advertised`, `not_shared`, `blacklisted`, `capability(flags)`, `route(source)`, …) is
  documented in the Analytics page's refusal column header. A refusal that names a reason is a
  pointer to the layer that raised it.
- **`docs/routing.md`** — the current state in request order: §4 eligibility (who may serve),
  §5 ordering (who is tried first), §6 admission and queueing. §2 is the vocabulary the verdicts
  use (`supported`/`unsupported`/`unmeasured`, capability `true`/`false`/unreported, residency
  `ready`/`loading`/`unloaded`, live/not-live).
- **`scripts/loadtest` `probe` mode** — one request per advertised model, sequential: the census
  that answers "does every advertised model answer on the right route?" without adding load.
- **`python -m scripts.queue_guard`** (file form dies on import shadowing, #527) — the live-fleet
  check against the routing-spec rules.

## What this skill is not

It carries the one ruled investigation step and the pointers above. It is not a tuning guide —
`docs/routing.md` §13 indexes the defaults, and the reasoning behind a default belongs in the
#309 log entry for the ticket that moved it.
