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
`LLM_ROUTER_ENGINE_SECRET_PREVIOUS` only when the rows on its id reach zero. Rows naming a key
this process cannot read are counted separately and never rewritten — there is no plaintext left
to re-encrypt, so the only fixes are re-entering the key or restoring the old secret.
"""
from __future__ import annotations

import asyncio
from typing import Any

from sqlmodel import select

from .config import get_settings
from .db import get_session_factory
from .engine_keys import (
    REMEDY,
    EngineKeyUnreadable,
    accepted_keys,
    active_key_id,
    decrypt_engine_key,
    encrypt_engine_key,
    needs_reencrypt,
    stored_key_id,
)
from .logging_config import get_logger
from .models import Server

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


async def key_usage() -> list[dict[str, Any]]:
    """Every key id with stored engine keys on it, newest-largest first.

    `accepted` is the answer to "can this router still read them"; `active` is the answer to
    "should they move". Both belong on the Settings page for exactly one reason: an operator can
    only drop a retired secret when the rows on it say zero.
    """
    stored = await _live_keys()
    accepted = accepted_keys()
    active = active_key_id()
    counts: dict[str, int] = {}
    for _server_id, _name, ciphertext in stored:
        key = stored_key_id(ciphertext)
        counts[key] = counts.get(key, 0) + 1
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
    """Rows this router can read but that sit on another accepted key, so the drain can move them.

    Rows naming a key outside the accepted set are deliberately **not** counted: they are not
    pending, they are lost, and counting them would make the drain — and the Settings page — look
    permanently unfinished when the real answer is "re-enter this server's key".
    """
    accepted = accepted_keys()
    active = active_key_id()
    count = 0
    for _server_id, _name, ciphertext in await _live_keys():
        key = stored_key_id(ciphertext)
        if key != active and key in accepted:
            count += 1
    return count


async def reencrypt_stored_keys(limit: int = MIGRATION_BATCH) -> dict[str, Any]:
    """Rewrite up to `limit` rows onto the active key and report what is left.

    Rows whose ciphertext names a key this process does not accept are counted as unreadable and
    left exactly as they are: re-encrypting requires the plaintext, and the plaintext is what a
    dropped key destroyed. Each one also logs `decrypt_failed` naming its server (deduplicated).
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
    return {
        "active_key_id": active,
        "rewritten": rewritten,
        "remaining": await pending_count(),
        "unreadable_rows": unreadable_rows,
        "unreadable_key_ids": sorted(unreadable_keys),
    }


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
