"""#674 item 2: the table the cross-account sweep drives, shared by its test and the census guard.

One row per route that addresses an object by id and is not admin-only. `test_route_authz_census.py`
asserts this table covers every such route in the app, so a new `{id}` handler cannot escape the sweep;
`test_cross_account_refusal.py` drives each row twice — once as the object's owner (which must work)
and once as a signed-in stranger (which must not) — and reads the owner's rows afterwards.

Fields:

* `method`, `path` — the route, with the route table's own placeholder names so the census can match
  it against the app.
* `kind` — `rest` (JSON, `/admin/api/v1/...`) or `page` (the server-rendered surface, which answers a
  refusal by redirecting to its own page with an error flash, #229).
* `owner` — the status the owner gets. A tuple means "one of these", for routes whose answer depends
  on an engine that is not really running in a test.
* `stranger` — `(status, reason)`. `not_found` is the router's *"no such object"*, the shape #141
  chose so a stranger cannot tell a foreign object from a missing one; `not_mine` is *"not yours"*
  (403), which the virtual-profile surface has always used; `no_offers` is #83's capacity sentence,
  which says nobody offers this **to you** without naming who does; `redirect` is the page's own
  bounce, whose flash must say so.
* `body` — the JSON or form body both callers send, chosen so that an accepted request really would
  change the row: a refusal that leaves the row identical is then a measurement, not a coincidence.
* `overrides` — fixture keys other than the default ones that fill this row's placeholders. The page
  block uses its own server, key, token, profile and model rows because the REST block ends by
  deleting its own: an owner driven on a row the earlier half already removed would answer the
  stranger's question for the wrong reason.
* `owner_flash_ok` — the owner may legitimately get an error flash because the operation needs a live
  engine the test does not have. The stranger must still be refused; only the owner's flash is
  excused.
"""
from __future__ import annotations

SWEEP: list[dict] = [
    # --- the admin REST surface ---------------------------------------------------------------
    {"method": "GET", "path": "/admin/api/v1/servers/{server_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "PATCH", "path": "/admin/api/v1/servers/{server_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"display_name": "STRANGER LABEL"}},
    {"method": "GET", "path": "/admin/api/v1/servers/{server_id}/models", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "GET", "path": "/admin/api/v1/servers/{server_id}/edits", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "GET", "path": "/admin/api/v1/servers/{server_id}/route-gaps", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    # The one read that carries a credential: the connect instructions print the tunnel token.
    {"method": "GET", "path": "/admin/api/v1/servers/{server_id}/connect-instructions", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/disable", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/enable", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/refresh", "kind": "rest",
     "owner": (200, 502), "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/regenerate-token", "kind": "rest",
     "owner": (200, 400), "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/revoke", "kind": "rest",
     "owner": (200, 400, 404), "stranger": (404, "not_found"), "body": None},
    # The benchmark names the model by its **bare engine id**, which is what the route documents; the
    # public `<server>/<model>` spelling is a 422 from the schema, so this is the body that would
    # really spend someone's GPU minutes if it were accepted.
    {"method": "POST", "path": "/admin/api/v1/servers/{server_id}/benchmark", "kind": "rest",
     "owner": (200, 400, 409, 422, 502, 503), "stranger": (404, "not_found"),
     "body": {"model": "alpha"}},
    {"method": "GET", "path": "/admin/api/v1/keys/{key_id}/snippets", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "PATCH", "path": "/admin/api/v1/models/{row_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"cost_in_per_mtok": 9.0}},
    {"method": "DELETE", "path": "/admin/api/v1/models/{row_id}/cost", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "PATCH", "path": "/admin/api/v1/model-capabilities/{row_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"declared": {"tools": True}}},
    {"method": "PATCH", "path": "/admin/api/v1/model-params/{row_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"params": {"temperature": 0.9}}},
    {"method": "POST", "path": "/admin/api/v1/model-params/{row_id}/apply-to-server", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {}},
    {"method": "POST", "path": "/admin/api/v1/model-params/{row_id}/copy", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"copy_from": "{copy_src}"}},
    # Capacity answers a stranger with its own sentence rather than "not found": the model exists, but
    # no live server of *yours* offers it. Saying so is #83's scoping, and it must not name the owner.
    {"method": "GET", "path": "/admin/api/v1/model-capacity/{model_id:path}", "kind": "rest",
     "owner": 200, "stranger": (404, "no_offers"), "body": None},
    {"method": "GET", "path": "/admin/api/v1/virtual/{profile_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "PATCH", "path": "/admin/api/v1/virtual/{profile_id}", "kind": "rest",
     "owner": 200, "stranger": (403, "not_mine"), "body": {"strategy": "preferred_order"}},
    {"method": "DELETE", "path": "/admin/api/v1/virtual/{profile_id}", "kind": "rest",
     "owner": 204, "stranger": (403, "not_mine"), "body": None},
    {"method": "DELETE", "path": "/admin/api/v1/keys/{key_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None},
    # #748's revised ruling: a key's privacy confinement is the **owner's** to change after minting.
    # The body is the field that would really widen it; the stranger's 404 is the handler's record check.
    {"method": "PATCH", "path": "/admin/api/v1/keys/{key_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"privacy_mode": True}},
    # #691's routing blacklist: one row per caller's own exclusion. The list is private state —
    # a stranger sees 404 for an entry that is not theirs, exactly as for a missing one.
    {"method": "DELETE", "path": "/admin/api/v1/blacklist/{entry_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None},
    # #683's per-account notification channels. The list and create routes name no object, so they are
    # not on this table; the two that do are driven here. The test-send dials the fixture's target —
    # loopback, port 9 — so the owner's answer is `200` with `ok: false` and no delivery, which is the
    # route's own honest outcome and proves the route reached the send rather than bouncing the owner.
    {"method": "POST", "path": "/admin/api/v1/channels/{channel_id}/test", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "DELETE", "path": "/admin/api/v1/channels/{channel_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None},
    {"method": "DELETE", "path": "/admin/api/v1/tokens/{token_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None},
    {"method": "DELETE", "path": "/admin/api/v1/servers/{server_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None,
     "overrides": {"{server_id}": "doomed"}},
    # #1177 stage 1's peers. An invite belongs to one account, and three of its routes are writes that
    # decide where this router's traffic and trust go: re-pointing the address, minting a peering code
    # (#822: no surface mints a credential as another account), and tombstoning the relationship.
    {"method": "GET", "path": "/admin/api/v1/peers/{peer_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": None},
    {"method": "PATCH", "path": "/admin/api/v1/peers/{peer_id}", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {"display_name": "STRANGER LABEL"}},
    {"method": "POST", "path": "/admin/api/v1/peers/{peer_id}/rotate-code", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"), "body": {}},
    # Part 2's two handshake writes. Both decide *who this router trusts and what identity it shows
    # them*, so neither is an administrator's to make on somebody else's row (#141, #822). The handshake
    # row is driven **before** the code row on purpose: the fixture's peer has no code from the other
    # router, so the owner's dial is refused by the route before a socket is opened (`400`), rather than
    # reaching for a port no test is listening on.
    {"method": "POST", "path": "/admin/api/v1/peers/{peer_id}/handshake", "kind": "rest",
     "owner": 400, "stranger": (404, "not_found"), "body": None},
    {"method": "POST", "path": "/admin/api/v1/peers/{peer_id}/remote-code", "kind": "rest",
     "owner": 200, "stranger": (404, "not_found"),
     "body": {"code": "peer-code-from-their-router"}},
    # The federation-key mint (#1199): a write handing another router a credential into this
    # account's advertised models is the widening #141 reserves for the owner, and #822's rule
    # applied to the inbound half. The fixture peer never handshook (`invited`), so the owner's
    # mint is refused by the route's own gate (`409`, not active) before a credential exists —
    # the stranger never reaches that gate at all, and the 404 says so without confirming the row.
    {"method": "POST", "path": "/admin/api/v1/peers/{peer_id}/federation-key", "kind": "rest",
     "owner": 409, "stranger": (404, "not_found"), "body": None},
    {"method": "DELETE", "path": "/admin/api/v1/peers/{peer_id}", "kind": "rest",
     "owner": 204, "stranger": (404, "not_found"), "body": None},

    # --- the server-rendered surface ----------------------------------------------------------
    # Its own rows: the REST block has already deleted the objects it drove.
    {"method": "GET", "path": "/keys/{key_id}/config", "kind": "page",
     "owner": 200, "stranger": (303, "redirect"), "body": None,
     "overrides": {"{key_id}": "page_key"}},
    # The page's own post for the same field (#748): the owner saves, a stranger is bounced with the
    # page's "Key not found." flash. Absent `privacy_mode` is the owner *clearing* confinement.
    {"method": "POST", "path": "/keys/{key_id}/privacy", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{key_id}": "page_key"}},
    {"method": "POST", "path": "/keys/{key_id}/revoke", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{key_id}": "page_key"}},
    # #823's in-place tier edit, the same shape as #748's privacy box above. Unlike privacy the body
    # carries a value rather than a checkbox, and `priority` is a required form field, so an empty body
    # would answer the owner with a 422 instead of the 303 the row is here to measure. `high` is
    # chosen deliberately: the fixture's key is seeded `medium`, so the owner's save really moves the
    # row and the stranger's refusal is a measurement rather than a coincidence. `needs_live_key` puts
    # the row back into the state it needs — the revoke row above leaves `page_key` revoked, and #823
    # refuses a revoked key by design, which would otherwise answer the owner instead of writing.
    {"method": "POST", "path": "/keys/{key_id}/priority", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"priority": "high"},
     "overrides": {"{key_id}": "page_key"}, "needs_live_key": True},
    # #710: the waiting-bound box. Its handler refuses a plain account by **role**, like the Users
    # pages, because a bound an account lifts for itself protects nobody — so the owner here is refused
    # too, and `owner_role_refusal` says the reason is the role rather than the row's ownership. The
    # body is the value that would really move the row if it were accepted.
    {"method": "POST", "path": "/keys/{key_id}/bound", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"waiting_bound": "16"},
     "overrides": {"{key_id}": "page_key"}, "owner_role_refusal": True},
    {"method": "GET", "path": "/requests/{log_id}", "kind": "page",
     "owner": 200, "stranger": (303, "redirect"), "body": None},
    {"method": "GET", "path": "/servers/{server_id}/edits", "kind": "page",
     "owner": 200, "stranger": (303, "redirect"), "body": None,
     "overrides": {"{server_id}": "page_server"}},
    # #978: dismissing the card's administrator-edit line. The stranger is refused as everywhere else,
    # and the owner gets its 303 because the fixture server carries a recorded edit for the sweep's
    # owner — a dismiss of nothing would flash `info` instead, which is still a 303 either way.
    {"method": "POST", "path": "/servers/{server_id}/edits/dismiss", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{server_id}": "page_server"}},
    {"method": "POST", "path": "/servers/{server_id}", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"),
     # The body the card really posts. #755 makes Name, node type and share scope mandatory boxes, so
     # a POST without them is refused as `<field>: Field required` rather than reaching the write — and
     # the sweep has to send what a browser sends, or an owner's 303 here would be that refusal.
     "body": {"name": "{page_server_name}", "display_name": "STRANGER LABEL",
              "engine_url": "{engine_url}", "max_concurrent": "4", "node_type": "auto",
              "share_scope": "owner"},
     "overrides": {"{server_id}": "page_server"}},
    {"method": "POST", "path": "/servers/{server_id}/enabled", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"enabled": "off"},
     "overrides": {"{server_id}": "page_server"}},
    # Refresh and benchmark need an engine that answers; in a test there is none, so the owner's own
    # attempt legitimately flashes an error. The stranger must still get the page's "not yours".
    {"method": "POST", "path": "/servers/{server_id}/refresh", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{server_id}": "page_server"}, "owner_flash_ok": True},
    # Regenerate answers its own owner by re-rendering the page with the freshly minted run command
    # (#243), so 200 is the success; only a refusal bounces.
    {"method": "POST", "path": "/servers/{server_id}/regenerate", "kind": "page",
     "owner": (200, 303), "stranger": (303, "redirect"), "body": {},
     "overrides": {"{server_id}": "page_server"}},
    {"method": "POST", "path": "/servers/{server_id}/roll-name", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{server_id}": "page_server"}},
    {"method": "POST", "path": "/servers/{server_id}/benchmark", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"model": "delta"},
     "overrides": {"{server_id}": "page_server"}, "owner_flash_ok": True},
    {"method": "POST", "path": "/model-costs/{row_id}", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"cost_in": "9", "cost_out": "9"},
     "overrides": {"{row_id}": "page_model"}},
    {"method": "POST", "path": "/model-params/{row_id}", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"temperature": "0.9"},
     "overrides": {"{row_id}": "page_model"}},
    {"method": "POST", "path": "/model-params/{row_id}/apply", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{row_id}": "page_model"}},
    {"method": "POST", "path": "/model-params/{row_id}/copy", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"copy_from": "{page_copy_src}"},
     "overrides": {"{row_id}": "page_model"}},
    {"method": "POST", "path": "/models/{row_id}/context", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"),
     "body": {"declared_context_length": "131072"},
     "overrides": {"{row_id}": "page_model"}},
    {"method": "POST", "path": "/virtual/{profile_id}", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"),
     "body": {"name": "{page_profile_name}", "strategy": "preferred_order"},
     "overrides": {"{profile_id}": "page_profile"}},
    {"method": "POST", "path": "/virtual/{profile_id}/delete", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{profile_id}": "page_profile"}},
    {"method": "POST", "path": "/tokens/{token_id}/revoke", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{token_id}": "page_token"}},
    {"method": "POST", "path": "/servers/{server_id}/delete", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{server_id}": "page_doomed"}},
    # #1203: the Peers page's own posts. The REST block above already tombstoned its invite, so these
    # drive the page fixture's peer. Three of them decide where this router's traffic and trust go —
    # re-pointing, minting the invite code (#822), storing the other router's secret — and the last row
    # deletes the relationship, so it stays last.
    {"method": "POST", "path": "/peers/{peer_id}", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"display_name": "STRANGER LABEL"},
     "overrides": {"{peer_id}": "page_peer"}},
    {"method": "POST", "path": "/peers/{peer_id}/remote-code", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"code": "peer-code-from-their-router"},
     "overrides": {"{peer_id}": "page_peer"}},
    # Regenerating the invite code re-renders the page with the new value, the same way the server
    # card's regenerate does (#243): 200 is the success, and only a refusal bounces.
    {"method": "POST", "path": "/peers/{peer_id}/rotate-code", "kind": "page",
     "owner": 200, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{peer_id}": "page_peer"}},
    # The fixture peer has never handshook, so its own dial is refused before a socket opens — the
    # owner's flash is the route's honest answer, not a refusal of the owner.
    {"method": "POST", "path": "/peers/{peer_id}/handshake", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{peer_id}": "page_peer"}, "owner_flash_ok": True},
    {"method": "POST", "path": "/peers/{peer_id}/state", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {"state": "paused"},
     "overrides": {"{peer_id}": "page_peer"}},
    {"method": "POST", "path": "/peers/{peer_id}/delete", "kind": "page",
     "owner": 303, "stranger": (303, "redirect"), "body": {},
     "overrides": {"{peer_id}": "page_peer"}},

    # --- pages only an administrator may drive (role refusal, not ownership) ------------------
    # `owner_role_refusal` marks these: the sweep's owner is an ordinary account, so its own attempt
    # is refused too — by role, with "Admin access required." rather than "not yours". A stranger must
    # get the same bounce, and neither caller may have written anything.
    {"method": "POST", "path": "/settings/reset/{key}", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {"key": "queue_wait_timeout_s"}},
    {"method": "POST", "path": "/users/{user_id}/delete", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/{user_id}/mint-token", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/{user_id}/toggle-active", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/{user_id}/toggle-admin", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/pending/{pending_id}/approve", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/pending/{pending_id}/deny", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
    {"method": "POST", "path": "/users/invites/{code}/expire", "kind": "page", "owner_role_refusal": True,
     "owner": (303, 403), "stranger": (303, "redirect"), "body": {}},
]


def sweep_keys() -> set[tuple[str, str]]:
    """The (method, path) pairs this table drives, for the census's completeness rule."""
    return {(e["method"], e["path"]) for e in SWEEP}
