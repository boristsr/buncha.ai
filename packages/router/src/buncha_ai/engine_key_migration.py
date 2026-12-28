"""Move stored upstream keys onto the key this router wants them on (#247).

`engine_keys.py` answers *which* key a row needs and what to say when it cannot be read. This
module is the repair path: a bounded background drain plus one explicit action, both of which
rewrite `Server.engine_api_key_enc` from the key it is on to the active one
(`engine_secret`, or the legacy session-secret derivation when no engine secret is configured).

Why a drain rather than rewriting everything in one transaction: the rows are live credentials
that requests are reading concurrently, so a pass rewrites at most `MIGRATION_BATCH` rows and the
next pass continues. Nothing blocks a request, and a process that dies halfway simply leaves the
remainder pending — readable while the old key is still accepted.

The same pass reports the fleet's key distribution (`key_usage`), which is what makes "can I drop
the old secret yet?" a question with an answer: an accepted key may be removed from
`BUNCHA_AI_ENGINE_SECRET_PREVIOUS` only when the rows on its id reach zero. Rows naming a key
this process cannot read are counted separately and never rewritten — there is no plaintext left
to re-encrypt, so the only fixes are re-entering the key or restoring the old secret.

A second kind of stored credential joins the census in #325: `notify_gotify_token`, a runtime
setting held as the same envelope under the same key set. Counting it is the whole point — an
operator who retires an accepted secret because the page says no rows are left on it would
otherwise stop alerts with nothing saying so — so `Setting` rows named in
`settings_runtime.SECRET_RUNTIME_SETTINGS` are read, rewritten and reported here beside the server
rows, and the live settings field is updated with the new envelope so the provider keeps reading a
credential this process can decrypt.

A third joins it in #1177 stage 1: this router's own peering identity key, in `instanceidentity`. It
is one row rather than one per server, and it is the credential a peer's handshake verifies, so the
same three reads — census, pending count, drain — have to see it. The public half never moves: a peer
that verified this instance keeps its record of that key across an encryption rotation, and only an
identity rotation changes what a peer holds.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlmodel import select

from .config import get_settings
from .db import get_session_factory
from .engine_keys import (
    REMEDY,
    CredentialUnreadable,
    EngineKeyUnreadable,
    accepted_keys,
    active_key_id,
    decrypt_credential,
    decrypt_engine_key,
    encrypt_credential,
    encrypt_engine_key,
    needs_reencrypt,
    stored_key_id,
)
from .logging_config import get_logger
from .models import InstanceIdentity, Peer, Server, Setting
from .peering.identity import IDENTITY_SUBJECT, SINGLETON_ID
from .settings_runtime import SECRET_RUNTIME_SETTINGS, credential_subject, is_credential

log = get_logger("engine_keys")

# Rows rewritten per pass. The table holds one row per server, so this is generous for any real
# fleet while still bounding a pass on an unusually large deployment.
MIGRATION_BATCH = 200

# Guard against a pathological drain loop, not a limit any real fleet reaches: each pass rewrites
# rows off the pending set, so an empty fleet of servers finishes in one pass.
MAX_DRAIN_PASSES = 100


async def _live_keys() -> list[tuple[int, str, str]]:
    """(id, name, ciphertext) for every live server that has a stored engine credential."""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(Server.id, Server.name, Server.engine_api_key_enc).where(
                    Server.engine_api_key_enc.is_not(None), Server.deleted_at.is_(None)
                )
            )
        ).all()
    return [(row[0], row[1], row[2]) for row in rows if row[2]]


async def _live_credentials() -> list[tuple[str, str, str]]:
    """(setting key, subject, ciphertext) for every stored non-engine credential (#325).

    Only rows that really are #247's envelope count. A credential that comes from the environment is
    plaintext held in the process and has no row at all, and a value that is not an envelope cannot be
    moved onto another key because there is no key id to read — counting it would put a row in the
    census that no drain can ever clear, which is the failure this whole report exists to avoid.
    """
    factory = get_session_factory()
    found: list[tuple[str, str, str]] = []
    async with factory() as session:
        for key in sorted(SECRET_RUNTIME_SETTINGS):
            row = await session.get(Setting, key)
            if row is None:
                continue
            try:
                stored = json.loads(row.value_json)
            except (ValueError, TypeError):
                continue
            if isinstance(stored, str) and is_credential(stored):
                found.append((key, credential_subject(key), stored))
    return found


async def _live_identity() -> list[tuple[str, str, str]]:
    """The instance identity key in the same triple shape (#1177 stage 1), or nothing before it is minted.

    This is the third kind of stored credential the router holds — after a server's engine key and a
    notification token — and it is written with the same envelope under the same key set. Counting it
    is the whole point again: `key_usage` is the read an operator uses to decide a retired secret is
    safe to drop, and a peering identity left out of it would keep signing handshakes with the very
    key the page said nothing was reading.
    """
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(InstanceIdentity, SINGLETON_ID)
        if row is None or not is_credential(row.private_key_enc):
            return []
        return [(IDENTITY_SUBJECT, IDENTITY_SUBJECT, row.private_key_enc)]


async def key_usage() -> list[dict[str, Any]]:
    """Every key id with stored credentials on it — engine keys and settings credentials (#325).

    `accepted` is the answer to "can this router still read them"; `active` is the answer to
    "should they move". Both belong on the Settings page for exactly one reason: an operator can
    only drop a retired secret when the rows on it say zero.
    """
    stored = await _live_keys()
    accepted = accepted_keys()
    active = active_key_id()
    counts: dict[str, int] = {}
    for _server_id, _name, ciphertext in stored:
        key_id = stored_key_id(ciphertext)
        counts[key_id] = counts.get(key_id, 0) + 1
    # #325: a stored notification credential is the same kind of secret under the same key set, so it
    # belongs in this count. Left out, "no rows left on that id" would be a lie and retiring the
    # secret would stop alerts with nothing saying why.
    for _setting_key, _subject, ciphertext in await _live_credentials():
        key_id = stored_key_id(ciphertext)
        counts[key_id] = counts.get(key_id, 0) + 1
    # #1177: the instance identity key is a stored credential too, so it belongs in this count for the
    # same reason #325 gave for the Gotify token — retiring a secret the page says nobody is reading.
    for _name, _subject, ciphertext in await _live_identity():
        key_id = stored_key_id(ciphertext)
        counts[key_id] = counts.get(key_id, 0) + 1
    # #1177 part 2: a peer's code is stored under the same envelope and is used outbound, so it belongs
    # in the census for the same reason the Gotify token and the identity key do.
    for _peer_id, _subject, ciphertext in await _live_peer_codes():
        key_id = stored_key_id(ciphertext)
        counts[key_id] = counts.get(key_id, 0) + 1
    return [
        {
            "key_id": key,
            "rows": rows,
            "active": key == active,
            "accepted": key in accepted,
        }
        for key, rows in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


async def pending_count() -> int:
    """Stored credentials this router can read but that sit on another accepted key, so the drain can
    move them — server engine keys and settings credentials alike (#325).

    Rows naming a key outside the accepted set are deliberately **not** counted: they are not
    pending, they are lost, and counting them would make the drain — and the Settings page — look
    permanently unfinished when the real answer is "re-enter this server's key".
    """
    accepted = accepted_keys()
    active = active_key_id()
    count = 0
    for _server_id, _name, ciphertext in await _live_keys():
        key_id = stored_key_id(ciphertext)
        if key_id != active and key_id in accepted:
            count += 1
    for _setting_key, _subject, ciphertext in await _live_credentials():
        key_id = stored_key_id(ciphertext)
        if key_id != active and key_id in accepted:
            count += 1
    for _name, _subject, ciphertext in await _live_identity():
        key_id = stored_key_id(ciphertext)
        if key_id != active and key_id in accepted:
            count += 1
    for _peer_id, _subject, ciphertext in await _live_peer_codes():
        key_id = stored_key_id(ciphertext)
        if key_id != active and key_id in accepted:
            count += 1
    return count


async def reencrypt_stored_keys(limit: int = MIGRATION_BATCH) -> dict[str, Any]:
    """Rewrite up to `limit` server rows onto the active key and report what is left.

    Rows whose ciphertext names a key this process does not accept are counted as unreadable and
    left exactly as they are: re-encrypting requires the plaintext, and the plaintext is what a
    dropped key destroyed. Each one also logs `decrypt_failed` naming its server (deduplicated).

    Stored settings credentials (#325) are moved by the same action and reported in the same counts,
    so `remaining` and `unreadable_rows` describe every stored credential this router holds rather
    than only the engine ones.
    """
    active = active_key_id()
    rewritten = 0
    unreadable_rows = 0
    unreadable_keys: set[str] = set()
    factory = get_session_factory()
    async with factory() as session:
        servers = (
            await session.exec(
                select(Server).where(
                    Server.engine_api_key_enc.is_not(None), Server.deleted_at.is_(None)
                )
            )
        ).all()
        for server in servers:
            stored = server.engine_api_key_enc
            if stored is None or not needs_reencrypt(stored):
                continue
            try:
                plaintext = decrypt_engine_key(
                    stored, server_id=server.id, server_name=server.name
                )
            except EngineKeyUnreadable as exc:
                # `decrypt_engine_key` already logged `decrypt_failed` naming this server; the
                # pass only needs the aggregate, so a dropped secret is visible as a count too.
                unreadable_rows += 1
                unreadable_keys.add(exc.key)
                continue
            server.engine_api_key_enc = encrypt_engine_key(plaintext)
            session.add(server)
            rewritten += 1
            if rewritten >= limit:
                break
        await session.commit()
    # The settings credentials (#325) move in their own pass after the servers, outside `limit`: there
    # is one such row per credential key, so it cannot queue behind a fleet, and leaving it behind
    # would leave the census reporting a row this action never clears.
    credential_rewritten, credential_unreadable = await _reencrypt_credentials(unreadable_keys)
    rewritten += credential_rewritten
    unreadable_rows += credential_unreadable
    # #1177: the instance identity key moves in the same action. It is one row, and a router that keeps
    # signing peer handshakes with a secret this page just reported as unreadable is #247's incident
    # wearing a new name.
    identity_rewritten, identity_unreadable = await _reencrypt_identity(unreadable_keys)
    rewritten += identity_rewritten
    unreadable_rows += identity_unreadable
    codes_rewritten, codes_unreadable = await _reencrypt_peer_codes(unreadable_keys)
    rewritten += codes_rewritten
    unreadable_rows += codes_unreadable
    return {
        "active_key_id": active,
        "rewritten": rewritten,
        "remaining": await pending_count(),
        "unreadable_rows": unreadable_rows,
        "unreadable_key_ids": sorted(unreadable_keys),
    }


async def _reencrypt_credentials(unreadable_keys: set[str]) -> tuple[int, int]:
    """Move stored settings credentials onto the active key (#325); returns (rewritten, unreadable).

    The live settings field is rewritten with the new envelope too: the notification provider reads
    that field, so moving the row alone would leave the router dialling Gotify with a credential
    encrypted under the very key this pass is retiring.
    """
    rewritten = 0
    unreadable = 0
    factory = get_session_factory()
    async with factory() as session:
        for key, subject, stored in await _live_credentials():
            if not needs_reencrypt(stored):
                continue
            try:
                plaintext = decrypt_credential(stored, subject=subject)
            except CredentialUnreadable as exc:
                # `decrypt_credential` already wrote the named line with #247's remedy; the aggregate
                # is what the caller's report needs.
                unreadable += 1
                unreadable_keys.add(exc.key)
                continue
            envelope = encrypt_credential(plaintext)
            row = await session.get(Setting, key)
            if row is None:  # reset between the census and this write: nothing left to move
                continue
            row.value_json = json.dumps(envelope)
            session.add(row)
            setattr(get_settings(), key, envelope)
            rewritten += 1
        await session.commit()
    return rewritten, unreadable


async def _reencrypt_identity(unreadable_keys: set[str]) -> tuple[int, int]:
    """Move the instance identity key onto the active key (#1177 stage 1).

    One row, so no batch and no `limit`: the singleton is either on the active key or it is not. The
    public half is untouched, which matters — a peer that has already verified this instance's key must
    keep verifying it after a rotation of the *encryption*, and only a rotation of the identity itself
    changes what a peer holds.
    """
    rewritten = 0
    unreadable = 0
    factory = get_session_factory()
    async with factory() as session:
        for _name, subject, stored in await _live_identity():
            if not needs_reencrypt(stored):
                continue
            try:
                plaintext = decrypt_credential(stored, subject=subject)
            except CredentialUnreadable as exc:
                unreadable += 1
                unreadable_keys.add(exc.key)
                continue
            row = await session.get(InstanceIdentity, SINGLETON_ID)
            if row is None:  # removed between the census and this write
                continue
            row.private_key_enc = encrypt_credential(plaintext)
            session.add(row)
            rewritten += 1
        await session.commit()
    return rewritten, unreadable


async def _live_peer_codes() -> list[tuple[int, str, str]]:
    """The peering codes this router dials other routers with (#1177 stage 1, part 2).

    A fourth kind of stored credential after a server's engine key, a notification token and this
    router's own identity — and the argument for counting it is #325's unchanged: `key_usage` is what an
    operator reads before dropping a retired secret. A peer's code rides the same envelope, so a census
    that skipped it would report "nothing left on that id" while a handshake keeps dialling with it.

    Tombstoned peers are skipped: deleting a peer destroys the relationship, and a code belonging to a
    dead one is not a credential in service. The tuple carries the **row id**, not the handle, because a
    handle is reusable once its peer is tombstoned (§4's partial indexes cover live rows only) and the
    drain has to write back to the row this census read.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(Peer).where(Peer.remote_code_enc.is_not(None), Peer.deleted_at.is_(None))
            )
        ).all()
    subject = _peer_code_subject()
    return [(int(row.id), subject, stored)
            for row in rows
            if (stored := row.remote_code_enc) is not None and is_credential(stored)]


def _peer_code_subject() -> str:
    """The name the decrypt refusal should use for a peer's code.

    Deferred because the sentence lives in the peering package and `engine_key_migration` is imported
    earlier than it: importing at module scope would make the census part of the peering import graph to
    read one string.
    """
    from .peering.handshake import REMOTE_CODE_SUBJECT

    return REMOTE_CODE_SUBJECT


async def _reencrypt_peer_codes(unreadable_keys: set[str]) -> tuple[int, int]:
    """Move the stored peer codes onto the active key; returns (rewritten, unreadable).

    Rewriting only the envelope column is enough: a peer's code is used outbound and never published to
    the other side, so unlike the identity's public half nothing a peer holds depends on it.

    The write-back goes to the row the census read, by primary key. Looking it up by handle would be
    wrong here: a handle is reusable after a tombstone (#677's fold covers live rows only), so one
    dead row and one live row can share it, and the lookup would pick either — writing the live peer's
    code onto a tombstone and leaving the live peer dialing with the retired secret.
    """
    rewritten = 0
    unreadable = 0
    subject = _peer_code_subject()
    factory = get_session_factory()
    async with factory() as session:
        for peer_id, _subject, stored in await _live_peer_codes():
            if not needs_reencrypt(stored):
                continue
            try:
                plaintext = decrypt_credential(stored, subject=subject)
            except CredentialUnreadable as exc:
                unreadable += 1
                unreadable_keys.add(exc.key)
                continue
            row = (
                await session.exec(
                    select(Peer).where(Peer.id == peer_id, Peer.deleted_at.is_(None))
                )
            ).first()
            if row is None:  # deleted between the census and this write
                continue
            row.remote_code_enc = encrypt_credential(plaintext)
            session.add(row)
            rewritten += 1
        await session.commit()
    return rewritten, unreadable


async def drain_stored_keys(limit: int = MIGRATION_BATCH,
                            max_passes: int = MAX_DRAIN_PASSES) -> dict[str, Any]:
    """Run passes until nothing is pending, for the explicit "re-encrypt now" action (#247).

    Passes rather than one transaction: the rows are credentials live requests are reading, and a
    pass that is interrupted leaves the remainder pending and readable. The pass cap is a guard
    against a pathological loop, not a limit anyone with a real fleet reaches.
    """
    total = 0
    summary: dict[str, Any] = {
        "active_key_id": active_key_id(), "rewritten": 0, "remaining": 0,
        "unreadable_rows": 0, "unreadable_key_ids": [],
    }
    for _ in range(max_passes):
        summary = await reencrypt_stored_keys(limit)
        total += summary["rewritten"]
        if not summary["rewritten"]:
            break
    summary["rewritten"] = total
    return summary


async def run_migration_pass() -> dict[str, Any]:
    """One drain pass plus its reporting: what moved, and which keys this process cannot read.

    Split from the loop so the pass is testable without timing, and so the warning about an
    unreadable key id fires once per *distinct* set rather than once per cadence.
    """
    global _warned_keys
    summary = await reencrypt_stored_keys()
    if summary["rewritten"]:
        log.info(
            "engine_keys_reencrypted",
            rows=summary["rewritten"],
            remaining=summary["remaining"],
            active_key_id=summary["active_key_id"],
        )
    missing = frozenset(summary["unreadable_key_ids"])
    if missing and missing != _warned_keys:
        _warned_keys = missing
        log.warning(
            "engine_keys_unreadable",
            key_ids=sorted(missing),
            rows=summary["unreadable_rows"],
            note=REMEDY,
        )
    return summary


def reset_migration_warnings() -> None:
    """Forget which unreadable key ids have already been reported (tests, and after a fix)."""
    global _warned_keys
    _warned_keys = frozenset()


_warned_keys: frozenset[str] = frozenset()


async def engine_key_migration_loop() -> None:
    """Background drain (#247): keeps stored keys on the active key without blocking requests.

    It runs from boot, so the upgrade itself is what decouples pre-split rows from the session
    secret — a legacy row otherwise dies the first time the session secret is rotated, which is
    precisely the incident this ticket is about.
    """
    interval = get_settings().engine_key_migrate_interval_s
    while True:
        try:
            await run_migration_pass()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a bad row must not stop the drain for the rest of the fleet
            log.warning("engine_key_migration_failed", error=str(exc))
        await asyncio.sleep(interval)
