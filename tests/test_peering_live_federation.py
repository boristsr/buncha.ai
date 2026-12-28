"""Two real routers federating over TLS (#1212) — the first end-to-end proof of #1177 stage 1.

Every other peering test stops where a socket would start: `test_peering_handshake.py` drives its dial
through `httpx.MockTransport`, `test_peering_catalog.py` invites a peer at `https://127.0.0.1:8443` where
nothing answers, and `test_peer_catalog_door.py` checks the door and the pull against stubs in-process. A
stub proves our side is self-consistent. It cannot prove the four things this file asserts:

1. **A handshake completes over TLS.** §5 makes a peer's address HTTPS-only and the dial verifies, so the
   certificate exchange, the `127.0.0.1` SAN check and the trust store are part of the path a deployment
   takes and part of nothing a `MockTransport` takes.
2. **Both operators' halves agree.** The fingerprints each router recorded for the other are compared with
   what that router says about itself (`GET /peering/identity`) — §8's trust-on-first-use check, executed
   rather than described.
3. **A catalog arrives through the real health cycle.** The pseudo-server is not asserted to exist; it is
   asserted to become routable with the peer's model on it.
4. **Depth stays 1 between two routers that are each other's peers.** Both boxes invite each other and both
   host a model, so a relayed catalog would appear here as `lab-b/lab-a/…`. #1190's door is what stops that,
   and until now nothing but a unit test believed it.

Plus the credential story `docs/peering.md` states at §7: a federated id is advertised but answers `401`
until the operator pastes the peer's client key onto the pseudo-server's engine-key field, and clearing it
takes the federation back off the wire.

Runtime is a few tens of seconds (three child processes: two routers, one echo engine each side's own), so
this is long-set only (`slow`) and never part of `make test-quick`.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

import live_router
from live_router import expect

pytestmark = pytest.mark.slow

ACCOUNT = ("operator", "live-federation-password-1")


async def _router(name: str, directory, cert) -> live_router.LiveBox:
    """A router in its own process, trusting the throwaway CA both boxes were given.

    `SSL_CERT_FILE` is what makes the *router's own dial* verify the certificate the other box serves:
    `httpx` builds its context from the default trust store, which reads that variable. Without it the
    handshake leg would fail on an untrusted certificate, which is a property of the test fixture rather
    than of peering. `allow_private_engine_urls` is on because everything here is loopback; a real
    deployment needs neither.
    """
    box = await live_router.spawn(
        name, "buncha_ai.main:app", directory, cert=cert,
        extra_env={
            "BUNCHA_AI_DATA_DIR": str(directory / name),
            "BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME": ACCOUNT[0],
            "BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD": ACCOUNT[1],
            "BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS": "true",
            "BUNCHA_AI_LOG_LEVEL": "info",
            "SSL_CERT_FILE": str(cert),
        },
    )
    await box.bootstrap_token(username=ACCOUNT[0], password=ACCOUNT[1], label=f"live-{name}")
    return box


async def _engine(name: str, model: str, directory) -> live_router.LiveBox:
    """One of the repo's echo engines, advertising one id, on plain HTTP.

    Plain HTTP is deliberate: this is an inference engine behind a router, not a peer. §5's HTTPS rule is
    about the address a *router* dials, and the fake engine's own `[model] prompt` echo is what makes
    "which box answered" readable — `box-echo` can only have come from router-b's machine.
    """
    return await live_router.spawn(
        name, "live_engine:app", directory, extra_env={"LIVE_ENGINE_MODELS": model})


async def _host_a_model(box: live_router.LiveBox, name: str, engine: live_router.LiveBox) -> None:
    """Register an engine on this router and force the probe, so its model is routable now."""
    created = expect(
        await box.client.post("/admin/api/v1/servers", json={
            "name": name, "connect_mode": "direct", "engine_url": engine.base_url,
            "max_concurrent": 4}),
        201).json()
    refreshed = expect(
        await box.client.post(f"/admin/api/v1/servers/{created['id']}/refresh"), 200).json()
    assert refreshed["model_count"] == 1, f"{name} discovered no model: {refreshed}"


async def _server_row(box: live_router.LiveBox, name: str) -> dict:
    rows = expect(await box.client.get("/admin/api/v1/servers"), 200).json()
    for row in rows:
        if row["name"] == name:
            return row
    raise AssertionError(f"no server named {name!r} on {box.name}: {[r['name'] for r in rows]}")


async def _invite(box: live_router.LiveBox, handle: str, peer_base: str) -> tuple[int, str]:
    """Invite a peer and return `(id, shown-once code)`. HTTPS-only, per §5."""
    created = expect(
        await box.client.post("/admin/api/v1/peers",
                              json={"handle": handle, "base_url": peer_base}),
        201).json()
    assert created["state"] == "invited" and created["peering_code_present"]
    return int(created["id"]), created["peering_code"]


async def _paste(box: live_router.LiveBox, peer_id: int, code: str) -> None:
    stored = expect(
        await box.client.post(f"/admin/api/v1/peers/{peer_id}/remote-code", json={"code": code}),
        200).json()
    assert stored["remote_code_present"] is True


async def _wire_listing(wire: httpx.AsyncClient, key: str) -> list[str]:
    listed = expect(
        await wire.get("/v1/models", headers={"Authorization": f"Bearer {key}"}), 200).json()
    return [entry["id"] for entry in listed["data"]]


async def _ask(wire: httpx.AsyncClient, key: str, model: str, prompt: str) -> httpx.Response:
    return await wire.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}]},
    )


async def _ledger(box: live_router.LiveBox, model: str, *, statuses: set[int],
                  timeout_s: float = 20.0) -> list[dict]:
    """This router's rows for one requested id, newest first, once the log writer has flushed them.

    A request-log row is queued and written by `routing.log_writer_loop` on a ~2-second tick, so an
    attempt that has just answered is not yet readable. Polling for the statuses the test expects,
    with a bounded wait, is what makes this assert what the router recorded rather than when the
    writer happened to wake up. The failure message carries the rows it did see.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        rows = expect(await box.client.get("/admin/api/v1/analytics/requests",
                                          params={"window": "24h", "limit": 50}), 200).json()
        mine = [row for row in rows if row["model"] == model]
        if statuses <= {row["status"] for row in mine}:
            return mine
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(
                f"{box.name}'s ledger never recorded statuses {sorted(statuses)} for {model!r}; "
                f"it has {[row['status'] for row in mine]}")
        await asyncio.sleep(0.5)


async def test_two_routers_federate_catalog_and_one_request_over_tls(tmp_path):
    cert = live_router.make_tls(tmp_path)
    boxes: list[live_router.LiveBox] = []
    try:
        # --- two routers, each hosting one model on its own engine --------------------
        engine_a = await _engine("engine-a", "a-echo", tmp_path)
        engine_b = await _engine("engine-b", "box-echo", tmp_path)
        router_a = await _router("router-a", tmp_path, cert)
        router_b = await _router("router-b", tmp_path, cert)
        boxes += [engine_a, engine_b, router_a, router_b]

        await _host_a_model(router_a, "a-engine", engine_a)
        await _host_a_model(router_b, "box-engine", engine_b)

        key_a = expect(
            await router_a.client.post("/admin/api/v1/keys",
                                       json={"name": "live-a", "priority": "high"}),
            201).json()["key"]
        key_b = expect(
            await router_b.client.post("/admin/api/v1/keys",
                                       json={"name": "live-b", "priority": "high"}),
            201).json()["key"]

        async with httpx.AsyncClient(base_url=router_a.base_url, verify=live_router.ssl_context(cert),
                                     timeout=30.0) as wire_a, \
                httpx.AsyncClient(base_url=router_b.base_url, verify=live_router.ssl_context(cert),
                                  timeout=30.0) as wire_b:
            assert await _wire_listing(wire_a, key_a) == ["a-engine/a-echo"]
            assert await _wire_listing(wire_b, key_b) == ["box-engine/box-echo"]

            # --- each invites the other, and each pastes the other's code -------------
            a_peer, code_a = await _invite(router_a, "lab-b", router_b.base_url)
            b_peer, code_b = await _invite(router_b, "lab-a", router_a.base_url)
            await _paste(router_a, a_peer, code_b)
            await _paste(router_b, b_peer, code_a)

            # One dial verifies both rows: router-a challenges, signs with its own key, and
            # router-b records what it proved on *its* peer row. Nothing here is mocked — the
            # signature crossed two TLS sockets.
            dial = expect(
                await router_a.client.post(f"/admin/api/v1/peers/{a_peer}/handshake"), 200).json()
            assert dial["state"] == "active", dial
            assert dial["remote_key_fingerprint"], "verified without recording what it proved"
            answered = expect(
                await router_b.client.get(f"/admin/api/v1/peers/{b_peer}"), 200).json()
            assert answered["state"] == "active", (
                f"the answering side did not verify the caller: {answered['last_error']}")

            # §8's cross-check, executed: the fingerprint each box recorded about the other is the
            # fingerprint that box publishes about itself. This is the check the docs describe and no
            # test made before, because it needs two routers to say it.
            a_identity = expect(
                await router_a.client.get("/admin/api/v1/peering/identity"), 200).json()
            b_identity = expect(
                await router_b.client.get("/admin/api/v1/peering/identity"), 200).json()
            assert dial["remote_key_fingerprint"] == b_identity["fingerprint"], (
                "router-a recorded a fingerprint router-b does not publish")
            assert answered["remote_key_fingerprint"] == a_identity["fingerprint"], (
                "router-b recorded a fingerprint router-a does not publish")

            # --- the catalog arrives through the ordinary health cycle ----------------
            peer_row = await _server_row(router_a, "lab-b")
            refreshed = expect(
                await router_a.client.post(f"/admin/api/v1/servers/{peer_row['id']}/refresh"),
                200).json()
            assert refreshed["model_count"] == 1, (
                f"the peer's catalog door put nothing in its row: {refreshed}. "
                f"router-b's log:\n{router_b.tail_log()}")

            ids = await _wire_listing(wire_a, key_a)
            assert "a-engine/a-echo" in ids, "federation must not hide this router's own models"
            assert "lab-b/box-engine/box-echo" in ids, f"the federated id is not advertised: {ids}"
            # Both boxes are each other's peers, so a relayed catalog is reachable here rather than
            # hypothetical: router-b holds router-a's machine as `lab-a/…`, and if that were handed on
            # it would show up as a third-segment id under `lab-b/`.
            relayed = [i for i in ids if i.startswith("lab-b/lab-")]
            assert relayed == [], f"federation depth is 2, not 1: {relayed}"

            # --- the credential story (§7): advertised, refused, then served ----------
            federated = "lab-b/box-engine/box-echo"
            refused = await _ask(wire_a, key_a, federated, "hello from router a")
            assert refused.status_code == 401, (
                f"a peer row with no engine key should not route, and it answered "
                f"{refused.status_code}: {refused.text[:200]}")

            expect(
                await router_a.client.patch(f"/admin/api/v1/servers/{peer_row['id']}",
                                            json={"upstream_api_key": key_b}),
                200)
            served = await _ask(wire_a, key_a, federated, "hello from router a")
            assert served.status_code == 200, (
                f"the pasted client key did not put a credential on the wire: "
                f"{served.status_code} {served.text[:200]}")
            body = served.json()
            content = body["choices"][0]["message"]["content"]
            assert "[box-echo]" in content and "hello from router a" in content, (
                f"the answer did not come from router-b's engine: {content!r}")
            assert body["model"] == "box-engine/box-echo", body["model"]
            # The ledger on router-a attributes both attempts to the peer's row, so an operator
            # debugging a federated id can see which relationship answered — including the refusal
            # before the paste, which is the row that tells them the credential is missing.
            rows = await _ledger(router_a, federated, statuses={200, 401})
            assert rows[0]["server_name"] == "lab-b" and rows[0]["status"] == 200, rows[:3]
            # The `model` field is router-b's public id, not this router's federated spelling: the
            # answering router rewrites it, and router-a relays that. Worth asserting exactly, because
            # it is what tells an operator which box served a request when two boxes share a name.

            # Clearing the key takes the federation back off the wire the same way pausing does.
            expect(
                await router_a.client.patch(f"/admin/api/v1/servers/{peer_row['id']}",
                                            json={"upstream_api_key": ""}),
                200)
            again = await _ask(wire_a, key_a, federated, "second attempt")
            assert again.status_code == 401, (
                f"the cleared key is still on the wire: {again.status_code} {again.text[:200]}")

            # --- this side's pause takes the federated ids out of rotation ------------
            paused = expect(
                await router_a.client.patch(f"/admin/api/v1/peers/{a_peer}",
                                            json={"state": "paused"}), 200).json()
            assert paused["state"] == "paused"
            assert federated not in await _wire_listing(wire_a, key_a), (
                "a paused peer is still advertised")
            dial_refused = await router_a.client.post(f"/admin/api/v1/peers/{a_peer}/handshake")
            assert dial_refused.status_code == 409, (
                f"a paused peer accepted a dial: {dial_refused.status_code}")
            # Our pause is a routing switch, not a door we can close on the other box: §4.3 makes the
            # `409` the *answering* router's refusal when its own operator paused the relationship.
            # An operator-forced refresh therefore still reads the peer's catalog. It is the only thing
            # that dials a paused peer — the health cycle does not probe a disabled row.
            forced = expect(
                await router_a.client.post(f"/admin/api/v1/servers/{peer_row['id']}/refresh"), 200)
            assert forced.json()["model_count"] == 1, forced.json()

            resumed = expect(
                await router_a.client.patch(f"/admin/api/v1/peers/{a_peer}",
                                            json={"state": "active"}), 200).json()
            assert resumed["state"] == "active"
            assert federated in await _wire_listing(wire_a, key_a), (
                "the resume did not put the federated ids back")

            # --- the other box's pause is what actually closes the door ---------------
            # Router-b pauses its own row for router-a, so router-a's catalog read is refused and
            # discovery fails closed rather than falling back to `/v1/models` (#1190). This is the
            # asymmetry §4.3 documents, and it is only visible with two routers: a single-process test
            # has one pause and one door.
            expect(await router_b.client.patch(f"/admin/api/v1/peers/{b_peer}",
                                               json={"state": "paused"}), 200)
            closed = await router_a.client.post(f"/admin/api/v1/servers/{peer_row['id']}/refresh")
            assert closed.status_code == 502, (
                f"router-b's paused door still fed router-a's catalog: {closed.status_code} "
                f"{closed.text[:200]}")
            expect(await router_b.client.patch(f"/admin/api/v1/peers/{b_peer}",
                                               json={"state": "active"}), 200)
            expect(await router_a.client.post(f"/admin/api/v1/servers/{peer_row['id']}/refresh"), 200)

            # --- delete ends it and frees the handle ----------------------------------
            expect(await router_a.client.delete(f"/admin/api/v1/peers/{a_peer}"), 204)
            assert federated not in await _wire_listing(wire_a, key_a), (
                "a tombstoned peer is still routable")
            again_id, _ = await _invite(router_a, "lab-b", router_b.base_url)
            assert again_id != a_peer, "the handle was not released for reuse"
    finally:
        for box in boxes:
            await box.close()
