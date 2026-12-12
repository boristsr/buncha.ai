"""Mint or revoke a demo client key against the local dev router DB (helper for #92 / #93).

Not part of the load client itself. Client keys are high-entropy, shown once, and stored only as
SHA-256, so one is minted here for a demo and revoked afterwards to keep the dev DB clean. Attaching
the key to an admin user makes it route to every live server.

    python -m scripts.loadtest.mint_key create --user admin --name loadtest-demo
    python -m scripts.loadtest.mint_key revoke --id 7
"""
from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import func
from sqlmodel import select

from buncha_ai.admin.name_checks import fold_name
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import dispose_engine, get_session_factory
from buncha_ai.models import ClientKey, KeyPriority, User, utcnow


async def _create(user: str, name: str, priority: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        user_row: User | None = (await session.exec(
            # #677: `--user Admin` means the same account as `--user admin`.
            select(User).where(func.lower(User.username) == fold_name(user)).order_by(User.id)
        )).first()
        if user_row is None:
            user_row = (await session.exec(select(User).where(User.is_admin.is_(True)))).first()
        if user_row is None:
            raise SystemExit("no user to attach the key to")
        raw = generate_client_key()
        row = ClientKey(
            user_id=user_row.id, name=name, key_hash=hash_token(raw),
            key_prefix=key_prefix(raw), priority=KeyPriority(priority),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        print(json.dumps(
            {"key_id": row.id, "user_id": user_row.id, "prefix": row.key_prefix, "raw_key": raw}, indent=2
        ))


async def _revoke(key_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(ClientKey, key_id)
        if row is None:
            raise SystemExit(f"no client key with id {key_id}")
        # Soft revoke (matches the admin API): a key that already has RequestLog rows cannot be hard
        # deleted without a FK violation, and setting revoked_at is what stops it authenticating.
        row.revoked_at = utcnow()
        session.add(row)
        await session.commit()
        print(json.dumps({"revoked_id": key_id, "revoked_at": row.revoked_at.isoformat()}))


def main() -> None:
    parser = argparse.ArgumentParser(prog="mint_key", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="mint a new client key and print the shown-once raw key")
    create.add_argument("--user", default="admin", help="username to attach the key to (admin routes to all)")
    create.add_argument("--name", default="loadtest-demo")
    create.add_argument("--priority", default="high", choices=["low", "medium", "high"])
    revoke = sub.add_parser("revoke", help="revoke a client key by id (sets revoked_at; keys with request history cannot be hard-deleted)")
    revoke.add_argument("--id", type=int, required=True)

    args = parser.parse_args()
    try:
        if args.command == "create":
            asyncio.run(_create(args.user, args.name, args.priority))
        else:
            asyncio.run(_revoke(args.id))
    finally:
        asyncio.run(dispose_engine())


if __name__ == "__main__":
    main()
