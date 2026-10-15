"""First-boot bootstrap: guarantee an initial admin so the system is never lockout-stuck (§10.4)."""
from __future__ import annotations

import secrets
from typing import Any

import yaml
from sqlalchemy import func
from sqlmodel import select

from .config import Settings, get_settings
from .db import get_session_factory
from .logging_config import get_logger
from .models import User
from .security import hash_password


def _load_config_yaml(settings: Settings) -> dict[str, Any] | None:
    path = settings.config_yaml_path
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # malformed seed must not block startup
        get_logger("bootstrap").warning("config_yaml_unreadable", path=str(path), error=str(exc))
        return None
    return data if isinstance(data, dict) else None


async def bootstrap_admin() -> None:
    """Create the initial admin if no users exist yet. Idempotent."""
    log = get_logger("bootstrap")
    settings = get_settings()

    factory = get_session_factory()
    async with factory() as session:
        existing = await session.scalar(select(func.count()).select_from(User))
        if existing:
            return

        cfg = _load_config_yaml(settings) or {}
        admin_cfg = cfg.get("admin") or {}

        username = settings.bootstrap_admin_username or admin_cfg.get("username")
        password = settings.bootstrap_admin_password or admin_cfg.get("password")

        generated = False
        if not username:
            username = "admin"
        if not password:
            password = secrets.token_urlsafe(12)
            generated = True

        user = User(username=username, password_hash=hash_password(password), is_admin=True)
        session.add(user)
        await session.commit()

        if generated:
            # Never put the generated secret into the structured JSON logs — those are
            # shipped to log pipelines (§11). Print it once to the console so the operator
            # can sign in, and log only that a password was generated.
            log.warning(
                "bootstrap_admin_generated",
                username=username,
                note=(
                    "generated an ephemeral admin password and printed it to the console; "
                    "log in and change it immediately"
                ),
            )
            if settings.bootstrap_print_password:
                print(
                    "\n"
                    "================================================================\n"
                    "  First-boot bootstrap: generated an ephemeral admin password.\n"
                    f"    username: {username}\n"
                    f"    password: {password}\n"
                    "  Log in now and change it. It is printed once here and is NOT\n"
                    "  written to the structured logs. To avoid this, set\n"
                    "  LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD or seed data/config.yaml.\n"
                    "================================================================",
                    flush=True,
                )
        else:
            log.info("bootstrap_admin_created", username=username)
