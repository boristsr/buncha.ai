"""First-boot bootstrap: guarantee an initial admin so the system is never lockout-stuck (§10.4).

The seed can come from `LLM_ROUTER_BOOTSTRAP_ADMIN_*` or from `data/config.yaml`, and whoever
writes either can write it wrong. #246: bootstrap used to insert the row unchecked, which meant a
mis-typed seed could produce an admin whose username breaks the public model-id namespace
(`ops/beta` makes that account's profiles address as `ops/beta/fast`, which no client can resolve)
or whose password is a single character. Bootstrap now runs the same rule every other create path
runs (`account_rules.validate_username_password`) and **fails closed**: it refuses to create
anything and raises `BootstrapConfigError`, naming the key that is wrong and the minimum it broke,
so a failed first boot is diagnosable from the log alone. Blast radius is one boot — bootstrap only
runs when the user table is empty — so this can never stop an already-running instance.
"""
from __future__ import annotations

import secrets
from typing import Any

import yaml
from sqlalchemy import func
from sqlmodel import select

from .account_rules import password_error, username_error
from .config import Settings, get_settings
from .db import get_session_factory
from .logging_config import get_logger
from .models import User
from .security import hash_password


class BootstrapConfigError(RuntimeError):
    """First boot refused: the configured admin credentials are not usable (#246)."""


def _credential_problems(username: str, password: str, username_source: str, password_source: str) -> list[str]:
    """One line per broken value, each naming the key it came from — the whole diagnosis."""
    problems: list[str] = []
    username_problem = username_error(username)
    if username_problem is not None:
        problems.append(f"{username_source}: {username_problem}")
    password_problem = password_error(password)
    if password_problem is not None:
        problems.append(f"{password_source}: {password_problem}")
    return problems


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
        # A config.yaml seed can hold a non-string (a bare `username: 1234`), so make the value a
        # string before judging it — the wrong type then reports as the rule it breaks instead of
        # raising a TypeError from inside validation.
        username = str(username) if username else ""
        password = str(password) if password else ""

        generated = False
        if not username:
            username = "admin"
        if not password:
            password = secrets.token_urlsafe(12)
            generated = True

        # The rule every other create path applies (#246) — and it runs before anything is written,
        # so a rejected seed leaves no partial state behind. Values that were generated always
        # clear it, which is why the fallbacks are named as sources only for completeness.
        username_source = (
            "LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME" if settings.bootstrap_admin_username
            else "data/config.yaml (admin.username)" if admin_cfg.get("username")
            else "the generated default username"
        )
        password_source = (
            "LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD" if settings.bootstrap_admin_password
            else "data/config.yaml (admin.password)" if admin_cfg.get("password")
            else "the generated default password"
        )
        problems = _credential_problems(username, password, username_source, password_source)
        if problems:
            reason = "; ".join(problems)
            # The password is never logged — structured logs go to pipelines (§11). The username is
            # the thing the operator has to see, and it is a slug or not a slug.
            log.error(
                "bootstrap_admin_rejected",
                username=username,
                username_source=username_source,
                password_source=password_source,
                reason=reason,
            )
            raise BootstrapConfigError(
                f"first-boot bootstrap refused to create the admin: {reason} "
                "Nothing was created; fix the named key and start the router again."
            )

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
