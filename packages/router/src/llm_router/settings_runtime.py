"""Runtime settings overrides (§6.2, §10.1 Settings page, §10.2 config).

A whitelist of ``Settings`` fields can be changed at runtime and persisted to the
``Setting`` table (key → JSON value). Overrides are applied to the cached ``Settings``
instance, which routing code reads fresh via ``get_settings()``, so a change takes effect
immediately without a restart. Secrets and boot-only fields (secret key, data dir, host/
port, public URL, agent image, bootstrap credentials) are deliberately excluded.
"""
from __future__ import annotations

import json
from typing import Any

from sqlmodel import select

from .config import Settings, get_settings
from .db import get_session_factory
from .logging_config import get_logger
from .models import Setting
from .net import parse_allowlist

# key -> (type, min, max). None bounds are unbounded. Only these keys are runtime-editable.
RUNTIME_SETTINGS: dict[str, tuple[type, float | None, float | None]] = {
    "log_level": (str, None, None),
    "queue_global_depth": (int, 1, 100_000),
    "queue_per_server_factor": (int, 1, 1000),
    "queue_wait_timeout_s": (float, 0.0, 3600.0),
    "pin_ttl_s": (int, 1, 86_400),
    "keepalive_interval_s": (float, 0.5, 300.0),
    "rate_limit_per_key_per_min": (int, 0, 1_000_000),
    "health_check_interval_s": (float, 1.0, 3600.0),
    "health_failure_threshold": (int, 1, 100),
    "request_log_retention_days": (int, 1, 3650),
    "retention_interval_s": (float, 60.0, 86_400.0),
    "upstream_connect_timeout": (float, 0.5, 120.0),
    "upstream_read_timeout": (float, 1.0, 3600.0),
    "score_w_tps": (float, 0.0, 1.0),
    "score_w_lat": (float, 0.0, 1.0),
    "score_w_err": (float, 0.0, 1.0),
    "score_w_load": (float, 0.0, 1.0),
    "score_w_node": (float, 0.0, 1.0),
    "node_fast_tps_threshold": (float, 0.0, 100_000.0),
    "response_state_ttl_s": (int, 1, 86_400),
    "cookie_secure": (bool, None, None),
    # Client IP allow list (§11): a list of addresses / CIDR ranges. Empty = allow all.
    "ip_allowlist": (list, None, None),
    "trust_forwarded_for": (bool, None, None),
}


def _coerce(key: str, value: Any) -> Any:
    typ, lo, hi = RUNTIME_SETTINGS[key]
    if typ is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if typ is list:  # IP allow list: normalize/validate entries to CIDR strings (§11)
        return parse_allowlist(value)
    if typ is int:
        val = int(value)
    elif typ is float:
        val = float(value)
    else:  # str
        return str(value)
    if lo is not None and val < lo:
        raise ValueError(f"{key} must be >= {lo}")
    if hi is not None and val > hi:
        raise ValueError(f"{key} must be <= {hi}")
    return val


def defaults() -> dict[str, Any]:
    """The env/default values a fresh Settings() would carry for each runtime key."""
    fresh = Settings()
    return {key: getattr(fresh, key) for key in RUNTIME_SETTINGS}


async def _read_rows() -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(Setting))).all()
    out: dict[str, Any] = {}
    for row in rows:
        if row.key in RUNTIME_SETTINGS:
            try:
                out[row.key] = json.loads(row.value_json)
            except json.JSONDecodeError:
                continue
    return out


async def load_runtime_settings() -> dict[str, Any]:
    """Apply every persisted override to the cached Settings instance; returns them."""
    log = get_logger("settings")
    overrides = await _read_rows()
    settings = get_settings()
    applied: dict[str, Any] = {}
    for key, value in overrides.items():
        try:
            value = _coerce(key, value)
        except (ValueError, TypeError):
            log.warning("runtime_setting_invalid", key=key)
            continue
        setattr(settings, key, value)
        applied[key] = value
    if applied:
        log.info("runtime_settings_loaded", count=len(applied))
    return applied


async def get_runtime_overrides() -> dict[str, Any]:
    return await _read_rows()


async def set_runtime_setting(key: str, value: Any) -> Any:
    """Validate, persist, and apply one override. Raises KeyError/ValueError on bad input."""
    if key not in RUNTIME_SETTINGS:
        raise KeyError(f"Unknown or non-editable setting: {key}")
    value = _coerce(key, value)
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Setting, key)
        if row is None:
            row = Setting(key=key, value_json=json.dumps(value))
        else:
            row.value_json = json.dumps(value)
        session.add(row)
        await session.commit()
    setattr(get_settings(), key, value)
    return value


async def reset_runtime_settings() -> None:
    """Delete all overrides and restore the cached instance to env/default values."""
    factory = get_session_factory()
    async with factory() as session:
        for row in (await session.exec(select(Setting))).all():
            await session.delete(row)
        await session.commit()
    fresh = Settings()
    settings = get_settings()
    for key in RUNTIME_SETTINGS:
        setattr(settings, key, getattr(fresh, key))
