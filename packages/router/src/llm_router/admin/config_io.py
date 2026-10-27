"""Config export/import as plain JSON or YAML (§10.2, §16.8).

The exported document is the *configuration* surface an operator or AI agent drives:
runtime settings overrides, server definitions (non-secret fields only), virtual-model
profiles, and per-model prices. Secrets (password hashes, client keys, tunnel tokens,
upstream API keys) and ephemeral state (logs, metrics, pins, response state) are never
exported — importing regenerates tunnel tokens and leaves accounts/keys to their own
APIs. Import is idempotent and additive: it creates missing entries and updates mutable
fields, never deletes.

The same builder/section-appliers also seed the system on first boot from ``data/config.yaml``.
"""
from __future__ import annotations

import json
from typing import Any

import yaml
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.tokens import generate_tunnel_token, hash_token
from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import (
    ConnectMode,
    ModelAccessMode,
    NodeType,
    Server,
    ServerModel,
    Setting,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from ..names import SLUG_HINT, is_slug
from ..proxy.protocols import KNOWN_PROTOCOLS, parse_protocols
from ..proxy.ssrf import validate_engine_url
from ..settings_runtime import set_runtime_setting
from .name_checks import server_name_taken
from .sharing import sharing_widen_check

CONFIG_VERSION = 1


def _load_yaml(settings) -> dict[str, Any] | None:
    path = settings.config_yaml_path
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # malformed seed must not block startup
        get_logger("config").warning("config_yaml_unreadable", path=str(path), error=str(exc))
        return None
    return data if isinstance(data, dict) else None


def _profile_entries(raw: str) -> list[str]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for entry in data:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if model:
            out.append(str(model))
    return out


# --------------------------------------------------------------------------- export
def _selection_of(server: Server) -> list[str]:
    """#99: the server's model selection as a list (corrupt stored JSON → empty)."""
    try:
        raw = json.loads(server.model_selection_json or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(x) for x in raw] if isinstance(raw, list) else []


def _display_name_entry(entry: dict) -> str | None:
    """#207 label from a config entry: free text, trimmed. Absent or blank means no label.

    Deliberately not slug-checked and never compared for uniqueness: like every other additive
    field here it can only set a value, never delete one, so an import cannot strip a label that
    the instance already has.
    """
    raw = entry.get("display_name")
    if raw is None:
        return None
    return str(raw).strip() or None


def _protocols_entry(entry: dict, name: str, log) -> str:
    """Stored protocols_json for a config entry (#192): an absent key stays "[]" (never
    probed = OpenAI-only). Unknown protocol names are dropped with a warning — a typo in a
    config document must not silently make a server unroutable on the protocol filter."""
    raw = entry.get("protocols")
    if raw is None:
        return "[]"
    if not isinstance(raw, list):
        log.warning("config_server_protocols_skipped", name=name, reason="protocols is not a list")
        return "[]"
    names = {str(x).strip().lower() for x in raw if str(x).strip()}
    unknown = sorted(names - set(KNOWN_PROTOCOLS))
    if unknown:
        log.warning(
            "config_server_protocols_unknown", name=name, unknown=unknown,
            known=list(KNOWN_PROTOCOLS),
        )
    return json.dumps(sorted(names & set(KNOWN_PROTOCOLS)))


async def build_config(db: AsyncSession) -> dict[str, Any]:
    from ..settings_runtime import get_runtime_overrides

    servers = (
        await db.exec(select(Server).where(Server.deleted_at.is_(None)).order_by(Server.name))
    ).all()
    servers_out = [
        {
            "name": s.name,
            # #207: the label round-trips as-is (including None) — an export/import cycle keeps it
            # and never invents one. Absent in exports predating #207, which import as no label.
            "display_name": s.display_name,
            "connect_mode": s.connect_mode.value,
            "engine_url": s.engine_url,
            "max_concurrent": s.max_concurrent,
            "node_type": s.node_type.value,
            "share_scope": s.share_scope.value,
            # #98: single-model admission flag round-trips through the config document.
            "single_model_mode": s.single_model_mode,
            # #139: the nested-router opt-in round-trips too — an exported fleet that
            # deliberately routes through another router must restore with the gate open.
            "allow_nested_router": s.allow_nested_router,
            # #99: model availability control round-trips through the config document.
            "model_access_mode": s.model_access_mode.value,
            "model_selection": _selection_of(s),
            # #192: the *effective* wire-protocol set (never-probed servers export as
            # ["openai"], matching what routing honors).
            "protocols": sorted(parse_protocols(s.protocols_json)),
        }
        for s in servers
    ]

    # #168 gap 2: tombstoned profiles are never exported — a config round-trip must not
    # resurrect a deleted pool.
    profiles = (
        await db.exec(
            select(VirtualProfile).where(VirtualProfile.deleted_at.is_(None)).order_by(VirtualProfile.name)
        )
    ).all()
    owner_ids = {p.owner_id for p in profiles}
    owner_names = (
        {u.id: u.username for u in (await db.exec(select(User).where(User.id.in_(owner_ids)))).all()}
        if owner_ids else {}
    )
    profiles_out = [
        {
            "name": p.name,
            "owner": owner_names.get(p.owner_id),
            "strategy": p.strategy.value,
            "share_scope": p.share_scope.value,
            "entries": _profile_entries(p.entries_json),
        }
        for p in profiles
    ]

    # Per-model price (§10.1): aggregate across servers hosting the same model id.
    costs: dict[str, dict[str, float]] = {}
    for row in (await db.exec(select(ServerModel))).all():
        if (row.cost_in_per_mtok is None and row.cost_cached_in_per_mtok is None
                and row.cost_out_per_mtok is None):
            continue
        entry = costs.setdefault(row.model_id, {})
        if row.cost_in_per_mtok is not None:
            entry["cost_in_per_mtok"] = row.cost_in_per_mtok
        if row.cost_cached_in_per_mtok is not None:
            entry["cost_cached_in_per_mtok"] = row.cost_cached_in_per_mtok
        if row.cost_out_per_mtok is not None:
            entry["cost_out_per_mtok"] = row.cost_out_per_mtok
    costs_out = [{"model": m, **v} for m, v in sorted(costs.items())]

    return {
        "version": CONFIG_VERSION,
        "settings": await get_runtime_overrides(),
        "servers": servers_out,
        "virtual_profiles": profiles_out,
        "model_costs": costs_out,
    }


# --------------------------------------------------------------------------- import sections
async def _apply_settings(section: Any, result: dict[str, int]) -> None:
    for key, value in (section or {}).items():
        try:
            await set_runtime_setting(str(key), value)
            result["settings"] += 1
        except (KeyError, ValueError, TypeError):
            get_logger("config").warning("config_setting_skipped", key=str(key))


async def _apply_servers(db: AsyncSession, section: Any, admin_id: int, result: dict[str, int]) -> None:
    log = get_logger("config")
    allow_private = get_settings().allow_private_engine_urls
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        connect_mode = ConnectMode(entry.get("connect_mode", ConnectMode.tunnel.value))
        existing = (
            await db.exec(
                select(Server).where(Server.name == name, Server.deleted_at.is_(None))
            )
        ).first()
        if existing is None:
            # #207: bulk setup used to accept any non-empty name, so an import could create a
            # server whose name contains the `/` separator — which corrupts `split_prefixed`'s
            # first-slash split and makes that server's models unroutable by their public ids.
            # REST and the web form already enforced the slug; the importer now does too, and a
            # name that is a live account's username is refused for the same namespace reason.
            # Both checks run only on create: a grandfathered name already in the database (e.g.
            # one with spaces) stays importable, exactly as a rename grandfathers it.
            if not is_slug(name):
                log.warning("config_server_skipped", name=name, reason=SLUG_HINT)
                result["servers_skipped"] += 1
                continue
            taken = await server_name_taken(db, name)
            if taken is not None:
                log.warning("config_server_skipped", name=name, reason=taken)
                result["servers_skipped"] += 1
                continue
            engine_url = str(entry.get("engine_url") or "http://127.0.0.1:8000")
            if connect_mode == ConnectMode.direct:
                try:
                    validate_engine_url(engine_url, allow_private=allow_private)
                except ValueError as exc:  # SSRF guard (§11): skip the unsafe row
                    log.warning("config_server_skipped", name=name, reason=str(exc))
                    result["servers_skipped"] += 1
                    continue
            server = Server(
                owner_id=admin_id,
                name=name,
                # #207: the label rides the entry as free text; absent means no label.
                display_name=_display_name_entry(entry),
                connect_mode=connect_mode,
                engine_url=engine_url,
                max_concurrent=int(entry.get("max_concurrent") or 8),
                node_type=NodeType(entry.get("node_type", NodeType.auto.value)),
                share_scope=ShareScope(entry.get("share_scope", ShareScope.owner.value)),
                # #98: single-model mode at creation (default False = historical interleaving).
                single_model_mode=bool(entry.get("single_model_mode") or False),
                # #139 (additive): absent in exports predating #139 → default gate.
                allow_nested_router=bool(entry.get("allow_nested_router") or False),
                # #99: availability control on create (mode defaults to blocklist, selection empty).
                model_access_mode=ModelAccessMode(
                    entry.get("model_access_mode") or ModelAccessMode.blocklist.value
                ),
                model_selection_json=json.dumps(
                    [str(x) for x in entry.get("model_selection") or [] if str(x).strip()]
                ),
                # #192 (additive): absent in exports predating #192 → never probed. An
                # entry's protocols seed the server; its first fingerprint cycle re-derives
                # the set from the engine's own answers.
                protocols_json=_protocols_entry(entry, name, log),
            )
            if connect_mode == ConnectMode.tunnel:
                server.tunnel_token_hash = hash_token(generate_tunnel_token())
            db.add(server)
            await db.commit()
            result["servers_created"] += 1
        else:
            if entry.get("engine_url"):
                new_url = str(entry["engine_url"])
                if connect_mode == ConnectMode.direct:
                    try:
                        validate_engine_url(new_url, allow_private=allow_private)
                    except ValueError as exc:  # SSRF guard (§11): skip the unsafe update
                        log.warning("config_server_skipped", name=name, reason=str(exc))
                        result["servers_skipped"] += 1
                        continue
                existing.engine_url = new_url
            if entry.get("max_concurrent") is not None:
                existing.max_concurrent = int(entry["max_concurrent"])
            if entry.get("node_type"):
                existing.node_type = NodeType(entry["node_type"])
            if entry.get("share_scope"):
                # #141: sharing on a server the importer does not own is the owner's
                # prerogative — an import entry may only narrow it; a widening share_scope
                # is skipped (logged) while the entry's other fields still apply.
                new_scope = ShareScope(entry["share_scope"])
                error = await sharing_widen_check(db, existing, admin_id, new_scope, None)
                if error is not None:
                    log.warning("config_server_share_skipped", name=name, reason=error)
                else:
                    existing.share_scope = new_scope
            # #98: declarative like max_concurrent — a present key is applied, absent leaves
            # the server's flag untouched.
            if entry.get("single_model_mode") is not None:
                existing.single_model_mode = bool(entry["single_model_mode"])
            # #139: declarative config can open (or close) the nesting gate; the change
            # takes effect on the next discovery cycle, same as the REST/SSR paths.
            if entry.get("allow_nested_router") is not None:
                existing.allow_nested_router = bool(entry["allow_nested_router"])
            # #207: declarative like the flags above — a present label applies, "" clears it back
            # to none, an absent key leaves the server's label alone (an import of an older export
            # must not strip a label the instance has since acquired).
            if entry.get("display_name") is not None:
                existing.display_name = _display_name_entry(entry)
            # #192: a present protocols key REPLACES the pin (declarative, like the model
            # selection); absent leaves it untouched. Re-derivation by a fingerprint cycle
            # works the same as on the REST path.
            if entry.get("protocols") is not None:
                existing.protocols_json = _protocols_entry(entry, name, log)
            # #99: mode and selection are declarative — present keys are applied, absent
            # ones leave the server's control untouched (an explicit empty selection clears).
            if entry.get("model_access_mode"):
                existing.model_access_mode = ModelAccessMode(str(entry["model_access_mode"]))
            if "model_selection" in entry and isinstance(entry["model_selection"], list):
                existing.model_selection_json = json.dumps(
                    [str(x) for x in entry["model_selection"] if str(x).strip()]
                )
            db.add(existing)
            await db.commit()
            result["servers_updated"] += 1


async def _apply_virtual(db: AsyncSession, section: Any, admin_id: int, result: dict[str, int]) -> None:
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or not is_slug(name):
            continue
        strategy = VirtualStrategy(entry.get("strategy", VirtualStrategy.any.value))
        entries_json = json.dumps([{"model": str(m)} for m in (entry.get("entries") or [])])
        existing = (
            await db.exec(select(VirtualProfile).where(
                VirtualProfile.owner_id == admin_id, VirtualProfile.name == name,
                # #168 gap 2: match live rows only — a tombstone releases its name slot, so
                # the import creates a fresh profile instead of resurrecting the dead one.
                VirtualProfile.deleted_at.is_(None),
            ))
        ).first()
        if existing is None:
            db.add(VirtualProfile(owner_id=admin_id, name=name, strategy=strategy, entries_json=entries_json))
            result["profiles_created"] += 1
        else:
            existing.strategy = strategy
            existing.entries_json = entries_json
            db.add(existing)
            result["profiles_updated"] += 1
        await db.commit()


async def _apply_costs(db: AsyncSession, section: Any, result: dict[str, int]) -> None:
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("model") or "").strip()
        if not model:
            continue
        cin = entry.get("cost_in_per_mtok")
        ccached = entry.get("cost_cached_in_per_mtok")
        cout = entry.get("cost_out_per_mtok")
        rows = (await db.exec(select(ServerModel).where(ServerModel.model_id == model))).all()
        for row in rows:
            if cin is not None:
                row.cost_in_per_mtok = float(cin)
            if ccached is not None:
                row.cost_cached_in_per_mtok = float(ccached)
            if cout is not None:
                row.cost_out_per_mtok = float(cout)
            db.add(row)
        if rows:
            await db.commit()
            result["costs_updated"] += len(rows)


async def apply_config(cfg: dict[str, Any], *, admin_id: int) -> dict[str, int]:
    """Apply an imported config document. Additive/idempotent; returns per-section counts."""
    result = {
        "settings": 0,
        "servers_created": 0,
        "servers_updated": 0,
        "servers_skipped": 0,
        "profiles_created": 0,
        "profiles_updated": 0,
        "costs_updated": 0,
    }
    # Settings first (each override manages its own session), then the rest in one session.
    await _apply_settings(cfg.get("settings"), result)
    factory = get_session_factory()
    async with factory() as db:
        await _apply_servers(db, cfg.get("servers"), admin_id, result)
        await _apply_virtual(db, cfg.get("virtual_profiles"), admin_id, result)
        await _apply_costs(db, cfg.get("model_costs"), result)
    return result


# --------------------------------------------------------------------------- first-boot seed
async def _first_admin_id() -> int | None:
    factory = get_session_factory()
    async with factory() as db:
        admin = (
            await db.exec(select(User).where(User.is_admin == True).order_by(User.id))  # noqa: E712
        ).first()
        return admin.id if admin else None


async def _table_empty(model) -> bool:
    factory = get_session_factory()
    async with factory() as db:
        return not (await db.exec(select(model))).all()


async def seed_config_from_yaml() -> dict[str, int]:
    """Seed settings/servers/virtual profiles from ``data/config.yaml`` on first boot only."""
    cfg = _load_yaml(get_settings())
    if not cfg:
        return {}
    log = get_logger("config")
    result = {
        "settings": 0,
        "servers_created": 0,
        "servers_updated": 0,
        "servers_skipped": 0,
        "profiles_created": 0,
        "profiles_updated": 0,
        "costs_updated": 0,
    }

    if cfg.get("settings") and await _table_empty(Setting):
        await _apply_settings(cfg["settings"], result)

    if cfg.get("servers") and await _table_empty(Server):
        admin_id = await _first_admin_id()
        if admin_id is not None:
            factory = get_session_factory()
            async with factory() as db:
                await _apply_servers(db, cfg["servers"], admin_id, result)

    if cfg.get("virtual_profiles") and await _table_empty(VirtualProfile):
        admin_id = await _first_admin_id()
        if admin_id is not None:
            factory = get_session_factory()
            async with factory() as db:
                await _apply_virtual(db, cfg["virtual_profiles"], admin_id, result)

    if any(result.values()):
        log.info("config_seeded", **result)
    return result
