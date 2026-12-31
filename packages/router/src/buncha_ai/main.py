"""FastAPI app factory + lifespan + health endpoints (§16.1, §13)."""
from __future__ import annotations

import asyncio
import contextlib
import math
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from sqlalchemy.exc import TimeoutError as DBPoolTimeoutError
from starlette.routing import Route

from . import models  # noqa: F401  (registers every table on SQLModel.metadata, which #257's gate compares against)
from .admin import analytics as admin_analytics
from .admin import api as admin_api
from .admin import blacklist as admin_blacklist
from .admin import channels as admin_channels
from .admin import deployment_channels as admin_deployment_channels
from .admin import keys as admin_keys
from .admin import mcp_endpoint as admin_mcp
from .admin import model_capabilities as admin_model_capabilities
from .admin import model_capacity as admin_model_capacity
from .admin import model_costs as admin_model_costs
from .admin import model_params as admin_model_params
from .admin import models_catalog as admin_models
from .admin import peering as admin_peering
from .admin import servers as admin_servers
from .admin import users as admin_users
from .admin import virtual as admin_virtual
from .admin import web as admin_web
from .admin.body_guard import AdminBodyFloor
from .admin.config_io import seed_config_from_yaml
from .admin.origin_guard import AdminOriginFloor
from .auth.session_epoch import ensure_session_epoch
from .bootstrap import bootstrap_admin
from .config import Settings, get_settings
from .coordination import FLEET_LOOPS, claim_leadership, release_leadership, run_as_leader
from .db import dispose_engine, get_engine, get_session_factory
from .engine_key_migration import engine_key_migration_loop
from .logging_config import configure_logging, get_logger
from .models import utcnow
from .monitor import otel as otel_export
from .monitor.health import health_check_loop
from .monitor.retention import retention_loop
from .monitor.slow_log import SlowResponseLog
from .notify.channels import maybe_register_account_channels, maybe_register_deployment_channels
from .notify.manager import get_manager, notification_loop
from .notify.providers import maybe_register_gotify
from .notify.restart import reset as reset_restart_state
from .notify.restart import snapshot_fleet_at_start
from .peering import routes as peering_door
from .peering.catalog import open_missing_catalogs
from .peering.identity import ensure_instance_identity
from .proxy import realtime as proxy_realtime
from .proxy import router as proxy_router
from .proxy.admission_cache import clear as clear_admission_cache
from .proxy.admission_cache import ensure_shared_epoch_row, register_write_hooks
from .proxy.errors import OpenAIAPIError
from .proxy.protocols import ANTHROPIC
from .proxy.upstream_clients import close_all as close_upstream_clients
from .proxy.upstream_clients import register_write_hooks as register_upstream_write_hooks
from .public_posture import log_public_posture
from .routing.log_writer import flush_logs, flush_pins, init_log_queue, log_writer_loop
from .routing.metrics import load_scores_from_db, metrics_snapshot_loop, snapshot_to_db
from .routing.pins import pin_table
from .routing.prewarm import prewarm_loop
from .routing.queue_backend import (
    choose_backend,
    get_queue_backend,
    install_queue_backend,
)
from .schema_gate import ensure_schema
from .security_headers import SecurityHeaders
from .settings_epoch import (
    ensure_settings_epoch_row,
    register_settings_write_hooks,
    settings_reload_loop,
)
from .settings_runtime import load_runtime_settings
from .static_assets import AssetFiles  # #482: the mount that says how long an asset may be kept
from .tunnel import endpoint as tunnel_endpoint
from .tunnel.protocol import MAX_MESSAGE_BYTES
from .worker_lease import (
    WorkerAlreadyRunningError,
    claim_worker_lease,
    release_worker_lease,
    worker_heartbeat_loop,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Readiness flag — flipped false on SIGTERM/drain so /readyz goes unhealthy (§13).
_state = {"ready": False}


def log_secret_config(settings: Settings, log: Any) -> None:
    """Startup warnings about the two secrets (#247) — separate helpers so a test can assert the
    wording without restarting the app.

    Both halves are deliberately *warnings*, not refusals: an instance with no `engine_secret`
    still works, and a throwaway dev instance must stay frictionless. What it must not do is fail
    silently at the next restart, so the lines name the field to set.
    """
    if settings.session_secret_from_legacy_name:
        # Loud, because the rename is the one upgrade step that can silently lose a deployment's
        # secret: the old name still works, but only as an alias (#247).
        log.warning(
            "session_secret_name_retired",
            note=(
                "BUNCHA_AI_SECRET_KEY is retired — rename it to BUNCHA_AI_SESSION_SECRET. "
                "Stored upstream API keys are still encrypted under a key derived from this value "
                "until they are re-encrypted with BUNCHA_AI_ENGINE_SECRET (#247)."
            ),
        )
    if settings.session_secret_is_ephemeral:
        log.warning(
            "ephemeral_session_secret",
            note="BUNCHA_AI_SESSION_SECRET not set; sessions will not survive a restart",
        )
    if not settings.engine_secret:
        # A router with no engine secret still works — it encrypts upstream keys under a
        # derivation of the session secret, which is what every pre-#247 row uses. With an
        # ephemeral session secret that derivation dies with the process, so the key is orphaned
        # within one restart: say which field to set (#247's decided "allow, but warn loudly").
        log.warning(
            "engine_secret_unset",
            note=(
                "BUNCHA_AI_ENGINE_SECRET not set, so upstream API keys are encrypted under a key "
                "derived from the session secret. "
                + (
                    "This process's session secret is ephemeral, so every stored upstream key "
                    "becomes unreadable at the next restart. "
                    if settings.session_secret_is_ephemeral
                    else "Rotating the session secret would then orphan those keys too. "
                )
                + "Set BUNCHA_AI_ENGINE_SECRET and re-encrypt the stored keys (#247)."
            ),
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    # Level here is the environment's; a stored override is applied by `load_runtime_settings()`
    # below, which now moves the logging stack with it (#781 — the old order read the row after the
    # logger had been fixed at the environment value, so a saved level never took effect at boot).
    configure_logging(settings.log_level)
    log = get_logger("lifespan")

    log_secret_config(settings, log)

    if settings.cors_allow_origins:
        # Loud on purpose: CORS grants were enabled (#118), so an operator who flips the
        # env var sees the grant confirmed in the startup record.
        log.warning("cors_origins_enabled", origins=settings.cors_allow_origins)

    engine = get_engine()
    # #630: admission reads the fleet/grant/model read-set from an in-process cache that only a write
    # invalidates. The hooks are class-level, so they must be on before any session in this process can
    # write — otherwise a write in the window before startup finished would leave the cache holding the
    # rows it just changed, with no clock to age them out. `clear()` is the same reason in the other
    # direction: nothing here may serve a read-set from before this process began.
    register_write_hooks()
    clear_admission_cache()
    # #529: the same class-level-listener discipline for the outbound clients, which are retired by the
    # writes that say a server is gone or switched off. Registered beside #630's because they are the same
    # kind of object: process state keyed by server id, watched at the session class so no write path can
    # forget to say so.
    register_upstream_write_hooks()
    # #1176 stage 2: the same class-level-listener discipline for the settings stamp. A write to a
    # `Setting` row bumps `settingsepoch` inside its own transaction, which is how a second worker
    # learns that a timeout, a credential or a log level moved in a process it shares no memory with
    # (#985 §1). On before the first session of this process can write, for #630's reason: a write in
    # the window before startup finished would otherwise be published with no stamp to announce it.
    register_settings_write_hooks()
    # Schema lifecycle (#257): startup creates the schema only on an empty database and otherwise
    # verifies what is there, refusing to boot against a schema behind this build. The old
    # unconditional `create_all` could half-apply a release — its tables yes, its columns no — and
    # left the router healthy-looking until a query named a missing column. Alembic remains the
    # migration path for an existing database (§6); this is what makes the skew impossible to miss.
    async with engine.begin() as conn:
        await conn.run_sync(ensure_schema)

    await bootstrap_admin()

    # First-boot seed from data/config.yaml (§10.2): settings/servers/virtual models.
    await seed_config_from_yaml()

    # Runtime settings overrides (§6.2): apply persisted values to the cached Settings
    # instance before any loop reads an interval/weight, so edits survive restarts.
    await load_runtime_settings()

    # #1034: one WARNING names the lax public-address combinations, before any loop starts, so an
    # operator configuring through an agent sees it in the startup output/logs. It sits here rather than
    # beside the other startup lines because `settings` is the cached instance the call above just
    # updated: run before it, this judged the environment only, so a box addressed publicly by a
    # Settings-page row started silent while that same card warned (#1034's review). Keep it below
    # `load_runtime_settings()` — `tests/test_public_posture.py` holds the order.
    log_public_posture(settings, log)

    # Browser-session epoch (#247): read it, and honour BUNCHA_AI_SESSION_EPOCH. A new value in
    # the environment bumps it, which invalidates every cookie a browser holds — the half of a
    # secret rotation that a still-accepted old secret would otherwise leave alive.
    async with get_session_factory()() as session:
        await ensure_session_epoch(session, get_settings().session_epoch or None)
        # #839: the singleton row that bounds how long another worker may answer admission from
        # #630's read-set. Created here (and by its migration) because a database built by
        # `create_all` has the table and no row, and an absent row is read as "trust nothing",
        # which is correct but misses every admission cache for the life of the instance.
        await ensure_shared_epoch_row(session)

    # #1176 stage 2: the settings stamp beside the other two epochs. Called after
    # `load_runtime_settings()` because this process has now applied exactly what the rows say, so it
    # adopts the row's value and its own tick has nothing to reload; a worker that started before
    # another wrote settings reloads on its first tick instead.
    await ensure_settings_epoch_row()

    # Peering identity (#1177 stage 1): mint this instance's UUID and ed25519 keypair on first boot.
    # Before the worker lease, and before any invite can be answered, because the identity is what a
    # handshake replies with — a router that minted it lazily inside a handshake would date its own
    # identity from someone else's request.
    await ensure_instance_identity()

    # The pseudo-server a peer's catalog lives in (#1177 stage 1, part 3). A peer verified before that
    # commit shipped has a proved identity and no row of its own, and nothing else creates one: the
    # handshake is the only other caller and it does not re-run by itself. This sweep is what makes an
    # upgraded database reach the state `docs/peering.md` describes instead of leaving a peer `active`
    # with no namespace under it.
    await open_missing_catalogs()

    # Gotify provider (#111, #325): always on the bus, deciding per send whether it has a URL and a
    # token to use — so setting either on the Settings page takes effect on the next event instead of
    # at the next restart. The token is the one provider credential that may become a Setting row: it
    # posts an alert and reads nobody's data, and it is stored as #247's envelope, masked on every
    # outward read, and decrypted only inside the send that posts it.
    maybe_register_gotify(get_manager())

    # #683: the account-facing provider, registered the same unconditional way. It reaches an event only
    # when that event is *about* an account that added a channel (the table in `notify/channels.py`), so
    # an installation where nobody has added one pays one payload lookup and sends nothing — and an
    # account that adds its first webhook needs no restart to use it, which is #325's argument applied
    # one door later.
    maybe_register_account_channels(get_manager())

    # #1230: the deployment-facing provider, registered the same unconditional way. It reaches every
    # event — the deployment's own channel contract is "receives everything", and the sentinel rows
    # (notify/channels.deployment_channels) are extra recipients beside the settings' Gotify, which
    # keeps firing exactly as it did (#683 Q2). An installation with no sentinel rows pays one empty
    # query per event, so a first deployment channel needs no restart.
    maybe_register_deployment_channels(get_manager())

    # Restart rule (#703): remember the tunnel servers this process inherits, before any loop or
    # agent connection can change one. A tunnel server's liveness is its link to *this* process, so a
    # router restart drops every link and each agent reconnecting looks like a machine coming back —
    # N notifications for a deploy. Snapshot first, and the first return of each of those machines is
    # muted (the write and its log line stay). Sockets are not open yet here, so nothing can race the
    # read.
    await snapshot_fleet_at_start()

    # Hot-path state: reload pins, reload the scores the previous process measured, start the log
    # queue, and launch background loops.
    await pin_table.load()
    # SPEC-S1 (#490): the EWMA the router paid for by measurement is its knowledge, and #386 ruling 5
    # ruled a restart must not discard it. The snapshot table exists for the dashboard; this is the
    # read-back that makes ranking the same machine the same way after a deploy as before it.
    seeded = await load_scores_from_db()
    # #985: one worker per database. Claim the singleton lease before any background loop starts
    # (or /readyz flips true); a second process against the same SQLite file is refused with the
    # holder named rather than multiplying guards, alerts, probes and queue state.
    try:
        worker_id = await claim_worker_lease()
    except WorkerAlreadyRunningError as exc:
        log.error("worker_lease_refused", error=str(exc))
        raise
    # #1176 stage 3: the fleet queue's backend, chosen from the same registry the claim above just
    # stamped — one live worker is the in-process fast path (each scheduler's `WaitQueue` *is* the
    # queue, and every shared-mode hook is gated on `shared`), more is the shared rows #1219 ruled.
    # With #985's guard up the count cannot exceed one in production, so this selects the
    # in-process backend at every boot today; the choice lives here so lifting the guard is a guard
    # change and not a second design.
    install_queue_backend(await choose_backend(worker_id))
    init_log_queue()

    # #1176 stage 1: claim the fleet-loop leases before yielding, so an operator who reads
    # `GET /admin/api/v1/workers` the moment `/readyz` is green sees every loop named rather than
    # whatever the first background claim happened to write by then. A refused claim is not a fault:
    # another worker owns that loop, and this process's own task stands by and retries on the standby
    # cadence. With one worker — the only shape #985's guard accepts today — all six are granted.
    for loop_name in FLEET_LOOPS:
        if not await claim_leadership(loop_name, worker_id):
            log.debug("leader_claim_waiting", loop=loop_name, worker_id=worker_id)

    # Health checks (§11): probe /v1/models every interval — this also refreshes model
    # discovery (§6.6) and applies the degraded/online rules.
    #
    # #1176 stage 1: the six loops below that act on the *fleet* rather than on this process's own
    # work run only while this worker holds their named leader lease. With one worker that claim is
    # always granted, so cadence and the first pass at boot are unchanged; what it buys is that a
    # second worker cannot probe the same engine twice, deliver the same alert twice, or contend with
    # itself over `VACUUM` (#985 §2). `log_task` is deliberately not leader-guarded: it drains this
    # process's own write queue, so parking it behind a lease would strand rows nobody can flush.
    health_task = asyncio.create_task(run_as_leader("health", worker_id, health_check_loop))
    # Metrics snapshot (§6.3) — a snapshot from every worker would be last-writer-wins on the
    # dashboard, which is the arbitrary-number failure #985 measured.
    metrics_task = asyncio.create_task(
        run_as_leader("metrics", worker_id,
                      lambda: metrics_snapshot_loop(settings.health_check_interval_s))
    )
    # The request-log writer (§9) is this process's own queue: guarded per worker, not per fleet.
    log_task = asyncio.create_task(log_writer_loop())
    # Retention pruning (§9): bounded RequestLog / ServerMetrics / ResponseState.
    retention_task = asyncio.create_task(run_as_leader("retention", worker_id, retention_loop))
    # Notification bus (#110): delivers queued events to providers and ticks the spike detector.
    notify_task = asyncio.create_task(run_as_leader("notify", worker_id, notification_loop))
    # Upstream-key drain (#247): moves stored engine credentials onto the active engine key, and
    # reports a key id this process cannot read. Its first pass runs at startup, which is what
    # decouples rows written before the split from the session secret.
    key_task = asyncio.create_task(run_as_leader("engine-keys", worker_id, engine_key_migration_loop))
    # Idle-time pre-warm (#334): warms the fleet's most-used model on a machine that is doing nothing
    # else. Off by default, and a pass asks nothing of an engine until an operator turns it on.
    prewarm_task = asyncio.create_task(run_as_leader("prewarm", worker_id, prewarm_loop))
    worker_lease_task = asyncio.create_task(worker_heartbeat_loop(worker_id))
    # #1176 stage 2: this worker's own settings tick. Deliberately not leader-guarded, for the same
    # reason as the request-log writer: applying settings is work on *this* process, so a worker standing
    # by on a lease would be a worker ignoring the rows it is serving. It reads one row every 2 s, the
    # cadence the heartbeat above already keeps.
    settings_task = asyncio.create_task(settings_reload_loop())

    # The MCP session manager is opened here rather than by the endpoint's own app: Starlette does not
    # run the lifespan of a delegated sub-app, and the SDK refuses every request until `run()` has been
    # entered (`admin/mcp_endpoint.py` answers 503 until then). Closing it as this block unwinds puts the
    # cut-off at the start of shutdown, before the drain below, so a harness mid-tool-call loses the call
    # rather than the log flush.
    async with app.state.mcp_endpoint.run():
        _state["ready"] = True
        log.info("startup_complete", data_dir=str(settings.data_dir), scores_restored=seeded)
        yield
        _state["ready"] = False
    # The restart pardon set belongs to a running process (#703): this one is finished, and whatever
    # announced the tunnels dropping is already done — uvicorn closes the WebSocket connections
    # before it sends the lifespan shutdown event. Clearing here means no test, and no process that
    # restarts its own app, inherits a previous process's pardons.
    reset_restart_state()
    log.info("shutdown_begin", draining=True)
    health_task.cancel()
    metrics_task.cancel()
    log_task.cancel()
    retention_task.cancel()
    notify_task.cancel()
    key_task.cancel()
    # Cancelled before the log writer is drained, so a load abandoned mid-window still records its
    # `prewarm_load` row (#334 scope 7) rather than vanishing with the task.
    prewarm_task.cancel()
    worker_lease_task.cancel()
    # Cancelled with the heartbeat, and before the log flush: nothing queues on it, so there is no
    # drain to wait for — it only reads one row and, when the stamp has moved, applies the rows.
    settings_task.cancel()
    # Named by the loop each one runs, because `run_as_leader` reports its failure by name and
    # asyncio's own names (`Task-32`) are not something an operator can act on.
    for task_name, task in (("health", health_task), ("metrics", metrics_task),
                            ("log-writer", log_task), ("retention", retention_task),
                            ("notify", notify_task), ("engine-keys", key_task),
                            ("prewarm", prewarm_task), ("worker-heartbeat", worker_lease_task),
                            ("settings", settings_task)):
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            # A loop that died on its own has already stopped, and `run_as_leader` deliberately
            # raises a loop's failure into whatever awaits it (#1176) so it cannot vanish. It must
            # not also be able to stop this: everything below is work the process owes whoever is
            # reading its database — the ledger and pin flush, the fleet-lease release, the final
            # snapshot, the worker row, and the pool release. Measured on the quick set: the
            # on-demand compaction route ran `VACUUM`, the health loop's lease renewal landed on
            # that lock and raised after `busy_timeout`, and this `await` aborted the lifespan, so
            # the pool stayed open and the next module's WAL fold reported busy (#1224's symptom,
            # and the `database is locked` that failed `tests/test_retention_compact.py`).
            # Loud rather than silent: that loop is gone for the rest of this process, which is the
            # fact an operator needs.
            log.warning("background_task_failed", task=task_name, error=str(exc)[:200])
    try:
        await flush_logs()
        await flush_pins()  # #396: pins ride the same writer, so the last seconds still reach the table
        # #1176 stage 1: give the fleet loops back, so the next start claims them immediately instead
        # of waiting out the lease TTL. Only leases this worker still owns are released — a lease
        # taken over after a stale heartbeat belongs to whoever took it, and dropping it would hand
        # the same loop to a third process while that one is running it.
        for loop_name in FLEET_LOOPS:
            with contextlib.suppress(Exception):
                if not await release_leadership(loop_name, worker_id):
                    log.debug("leader_release_skipped", loop=loop_name, worker_id=worker_id)
        # SPEC-S1 (#490): and so do the scores. One last snapshot here means a deploy loses nothing to
        # the interval the next process would otherwise have to re-measure from scratch.
        await snapshot_to_db()
        # #529: the outbound clients are per-process too. Closed here rather than left to GC because a
        # client owns a pool of keepalive sockets to somebody's engine, and this process is finished
        # with them. Any stream still holding one at this point has outlived uvicorn's drain, and gets
        # what it gets.
        await close_upstream_clients()
        # #985: release the singleton worker lease on a clean shutdown so the next start needs no wait.
        # Conditional on ownership: an expired lease taken over by a new worker is not this one's to drop.
        if not await release_worker_lease(worker_id):
            log.warning("worker_lease_release_skipped", worker_id=worker_id,
                        note="the row was already gone or owned by another worker")
        # #1176 stage 3: close the fleet queue's backend connection. Shared mode only — the
        # in-process backend holds nothing — and every task that could hold a shared pass in flight
        # was cancelled and gathered above, so nothing is mid-statement on the connection being
        # closed. Uninstalling after the close keeps a late straggler from using a closed one.
        queue_backend = get_queue_backend()
        if queue_backend is not None:
            await queue_backend.close()
            install_queue_backend(None)
    finally:
        # In a `finally` for the same reason as above: the pool is what holds this process's database
        # file, and a drain step that raised would otherwise leave it open past the lifespan for
        # nobody to close.
        await dispose_engine()
    log.info("shutdown_complete")
    # #685: flush and stop the OTel exporters last, so `shutdown_complete` is itself exportable and the
    # batch processor's pending window reaches the backend instead of dying with the interpreter. A
    # blocking call on purpose — the alternative is losing the few seconds that most often hold the
    # failure an operator was chasing. Inert when no OTLP endpoint was configured.
    otel_export.shutdown()


# --------------------------------------------------------------------------- disclosure file (#281)
# RFC 8252's well-known path. It is a *public*, unauthenticated path, so the only thing it can carry is
# what the operator chose to publish — which is why the default is blank and the blank state is a 404
# rather than a page saying "no contact configured". A scanner that finds nothing learns nothing.
SECURITY_TXT_PATH = "/.well-known/security.txt"

# `Expires:` is a rolling year from the response, not a stored date. Nothing in this router maintains a
# contact expiry, and a date nobody maintains keeps reading as a valid contact after it passes; renewing
# it on each response makes the line mean "still current as of now". Retiring a contact is setting
# `security_contact` back to blank, which takes the path down to a 404 — that is the real expiry lever,
# and it is one the operator has.
SECURITY_TXT_VALID_FOR = timedelta(days=365)


def security_txt_body(contact: str, now: datetime) -> str:
    """The two lines RFC 8252 asks for, in the order a parser reads them.

    Kept to `Contact:` and `Expires:` deliberately: `Acknowledgements`, `Policy` and `Preferred-Languages`
    are all things a deployment could say, but each would be a second setting an operator has to maintain
    to stay true, and a disclosure file that promises a bounty programme nobody runs is worse than one
    that only states where to send the report.
    """
    expires = now + SECURITY_TXT_VALID_FOR
    return f"Contact: {contact}\nExpires: {expires.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"


def _json_safe(value: Any) -> Any:
    """Replace the three numbers JSON has no spelling for with the spelling the caller used.

    `NaN`, `Infinity` and `-Infinity` are legal JavaScript and legal *input* JSON, and Python's own
    `json.dumps` emits them by default — so a client that serialised an overflowed float, or a
    JavaScript dashboard that stringified an `Infinity` from a zero-denominator rate, sends one without
    ever seeing it. Pydantic quotes that value back in its 422, Starlette refuses to encode it, and the
    refusal becomes a 500 (#663).

    Substituting the string the caller sent — rather than dropping the value or nulling it — is what
    keeps the refusal actionable: `detail[].input` is the field that tells a caller what it sent, and a
    caller that does not know it sent `NaN` has nothing to fix. `json.loads` of the body recovers the
    same string, so a client comparing against the value it built still matches.

    Recurses through the whole structure because a validation error nests arbitrarily (`loc` lists,
    `ctx` dicts), and returns anything it is not about unchanged: this is only the escape hatch for a
    value the encoder cannot represent, not a re-encoding of the error.
    """
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def create_app() -> FastAPI:
    settings = get_settings()
    # `redoc_url=None`: ReDoc is registered below instead of by FastAPI's default, because the default
    # page links Google Fonts. That one link is the difference between the CSP exemption this ticket
    # grants covering one CDN and covering two hosts (#281: the exemption narrows to jsdelivr alone).
    app = FastAPI(title=settings.app_name, version="0.2.1", lifespan=lifespan,
                  docs_url="/docs", redoc_url=None)

    # Request-body floor for the admin surfaces (#600): mounted first, so it is the innermost layer and the
    # last thing a request passes before a route parses its body — and every refusal it answers still leaves
    # through the CORS, slow-response and hardening layers above it. The inference surface is excluded by the
    # guard itself: §7's `max_request_body_bytes` in `proxy/router.py:_read_body` is that surface's bound, at
    # a ceiling an order of magnitude larger because a prompt is a payload and a form is not.
    app.add_middleware(AdminBodyFloor)

    # Cross-site refusal for cookie-authenticated admin API writes (#964): mounted above the body floor,
    # so a hostile request is answered without its body ever being buffered, and below CORS, the
    # slow-response guard and the hardening headers, so its 403 leaves with the same headers as any other
    # admin answer. One floor for the whole prefix, because thirteen routers declare this surface and a
    # check added per router is #600's gap with a different name.
    app.add_middleware(AdminOriginFloor)

    # CORS (#118): deny-all is the default posture — with an empty origin list no CORS
    # middleware is mounted at all and every surface keeps the browser-blocking behavior
    # docs/api.md §9 describes. A configured BUNCHA_AI_CORS_ALLOW_ORIGINS grants exactly the
    # listed origins: preflight short-circuits for them, and their requests get
    # Access-Control-Allow-Origin on every response. Credentials stay off (cookie auth is
    # same-origin; /v1 auth is the bearer key), and Starlette answers disallowed preflights
    # itself (400) while non-preflight requests keep reaching the routers.
    if settings.cors_allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allow_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-Priority"],
        )

    # Slow-response guard (#221): mounted outside everything so the measured duration covers auth,
    # the handler and the template render — the whole wait a browser sees before anything paints.
    # Pure ASGI rather than BaseHTTPMiddleware, so streaming responses are left alone (monitor/slow_log.py).
    app.add_middleware(SlowResponseLog)

    # Browser-facing hardening headers (#281): added last so this is the outermost layer and every
    # response leaves with them — pages, /v1, the admin API, /static, the docs pages, the health
    # endpoints and the error envelope. One place, because a header written per route is a header the
    # next router forgets.
    app.add_middleware(SecurityHeaders)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        if not _state["ready"]:
            return JSONResponse({"status": "draining"}, status_code=503)
        return {"status": "ready"}

    # ReDoc, registered rather than defaulted (#281). Everything about FastAPI's own `/redoc` is kept —
    # same path, same title, same bundle from jsdelivr — except `with_google_fonts=False`, which drops
    # the `<link>` to fonts.googleapis.com. Without that the CSP exemption this ticket grants for the
    # docs pages would have to name a second host, and a second host is one more thing to notice if it
    # ever starts serving something unexpected. `/docs` stays on FastAPI's default: its page loads
    # jsdelivr and cannot avoid the inline initialiser, so it needs the wider exemption anyway.
    @app.get("/redoc", include_in_schema=False)
    async def redoc_html() -> HTMLResponse:
        return get_redoc_html(openapi_url=app.openapi_url or "/openapi.json",
                              title=f"{settings.app_name} - ReDoc",
                              with_google_fonts=False)

    # RFC 8252's disclosure path (#281). Nothing is published unless the operator set
    # `security_contact`: unset answers 404 exactly as any other unknown path does, so a deployment
    # with no stated contact says that rather than inventing one, and an operator retiring a contact
    # takes the file back down from the Settings page. Read per request, because the setting is
    # runtime-editable and the file is the contact's only surface.
    @app.get(SECURITY_TXT_PATH, include_in_schema=False)
    async def security_txt() -> PlainTextResponse:
        contact = get_settings().security_contact
        if not contact:
            raise HTTPException(status_code=404)
        return PlainTextResponse(security_txt_body(contact, utcnow()),
                                 media_type="text/plain; charset=utf-8")

    # Router-generated errors → the envelope of the door they happened at (§7): the Messages
    # door answers in the Anthropic shape (#163 Phase 7), every other door keeps the shipped
    # OpenAI rendering byte-identical. Engine-served errors never reach here — they are
    # pass-through responses, not raised conditions.
    @app.exception_handler(OpenAIAPIError)
    async def _openai_error_handler(request, exc: OpenAIAPIError):
        if proxy_router.protocol_for_request(request) == ANTHROPIC:
            return exc.to_anthropic_response()
        return exc.to_response()

    # #395 step 5: the bounded SQLite pool raises this when all of its connections are checked out
    # for longer than the pool's own wait. Rendered as a refusal on purpose. `NullPool` could not
    # raise it — it had no limit — and when the pool was tried anyway the ticket measured what the
    # unhandled version looked like: 41 % of a run failed, p50 30.4 s, and the rows read as
    # `500 no_json_body`. A router that cannot get a database connection is **at capacity**, which
    # is exactly the condition the queue already answers with a named 503, and a client that sees a
    # 500 has no idea whether its request ran.
    #
    # It is handled at the door rather than where it is raised because a checkout is lazy: the
    # session is created at the start of the request and the connection is taken at its first query,
    # which is inside the handler, so there is no single caller to catch it.
    #
    # The status is 503 and `Retry-After` is `queue_full`'s floor of 1 s, not a drain estimate: the
    # router has not measured a queue in front of the pool, and #66's rule is that nothing is
    # invented for something it has not measured.
    @app.exception_handler(DBPoolTimeoutError)
    async def _db_pool_exhausted(request, exc: DBPoolTimeoutError):
        refusal = OpenAIAPIError(
            503, "Router is at capacity; try again shortly", "rate_limit_error",
            code="db_pool_exhausted", headers={"retry-after": "1"},
        )
        # Only the inference doors answer in an OpenAI-shape error; the admin API and the web UI
        # keep the FastAPI contract (`{"detail": "…"}`, `admin/api.py:73`), because a caller reading
        # an admin response schema must not be handed the OpenAI envelope.
        if not request.url.path.startswith("/v1"):
            return JSONResponse({"detail": refusal.message}, status_code=refusal.status,
                                headers=refusal.headers)
        if proxy_router.protocol_for_request(request) == ANTHROPIC:
            return refusal.to_anthropic_response()
        return refusal.to_response()

    # #663: FastAPI's own 422 used to crash on the way out, turning a correct refusal into a 500.
    #
    # A body naming a value JSON has no spelling for — `NaN`, or `1e999` overflowing to `inf` — is
    # rejected correctly by pydantic, whose error list quotes the offending value back so the caller can
    # see what it actually sent. Starlette then encodes that response with `allow_nan=False`
    # (`starlette/responses.py:203`, and rightly so: bare `NaN` is not valid JSON, so an encoder that
    # emitted it would hand the caller a body its own parser rejects). The quote cannot be encoded, the
    # render raises, and the caller that sent the bad body is told "Internal Server Error".
    #
    # Measured on the shipped build across the admin surface — `{"name": NaN}` on `/servers`, `/keys`,
    # `/users` and `/virtual`, three of them fields that are not even numbers, because the quote is of
    # the caller's JSON value rather than of the field's declared type. `/v1` is unaffected: it passes a
    # body through to the engine instead of validating it, so the 422 that dies is never built.
    #
    # The envelope stays exactly FastAPI's — `{"detail": jsonable_encoder(exc.errors())}`, the shape
    # every existing client and this repo's own tests already read — and only the value that cannot be
    # encoded is replaced, with the spelling the caller used. Dropping `input` would delete the one part
    # of a FastAPI refusal that is actionable: a caller that does not know it sent `NaN` cannot fix it.
    #
    # #777 hangs off the same hook: a browser that asks for a page whose **path** names a row by an id
    # the framework cannot read gets the page's own miss — the redirect and flash the handler writes for
    # "no such row" — because a page of `int_parsing` is not something a person can act on. Everything
    # else, including every machine caller, still reads the JSON below unchanged.
    @app.exception_handler(RequestValidationError)
    async def _validation_error(request, exc: RequestValidationError):
        page = await admin_web.page_id_failure(request, exc)
        if page is not None:
            return page
        return JSONResponse(status_code=422,
                            content={"detail": _json_safe(jsonable_encoder(exc.errors()))})

    app.include_router(tunnel_endpoint.router)
    app.include_router(proxy_router.router)  # OpenAI-compatible /v1
    app.include_router(proxy_realtime.router)  # /v1/realtime WebSocket turn path (#100)
    app.include_router(admin_api.router)
    app.include_router(admin_keys.router)
    app.include_router(admin_blacklist.router)  # routing blacklist self-service (#691)
    app.include_router(admin_channels.router)  # per-account notification channels (#683)
    app.include_router(admin_deployment_channels.router)  # deployment-wide channels (#1230)
    app.include_router(admin_servers.router)
    app.include_router(admin_models.router)  # discovered-model catalog (#62)
    app.include_router(admin_model_capacity.router)  # per-model concurrency capacity (#83)
    app.include_router(admin_users.router)
    app.include_router(admin_virtual.router)
    app.include_router(admin_model_costs.router)
    app.include_router(admin_model_params.router)  # per-model generation defaults (#150)
    app.include_router(admin_model_capabilities.router)  # declared capability tags (#64)
    app.include_router(admin_analytics.router)
    app.include_router(peering_door.router)  # the door a peer's router dials (#1177 stage 1)
    app.include_router(admin_peering.router)  # peer federation (#1177 stage 1)
    app.include_router(admin_peering.identity_router)  # this router's own identity (#1193)
    app.include_router(admin_web.router)  # SSR pages (mounted last: "/" catch-all)

    if STATIC_DIR.exists():
        # `AssetFiles` rather than `StaticFiles`, for one header: the vendored font faces get a year, the
        # CSS and JS keep revalidating (#482). `static_assets.py` is why those two are different answers.
        app.mount("/static", AssetFiles(directory=str(STATIC_DIR)), name="static")

    # MCP on the router's own address (#1160): the admin API's 36 agent tools over streamable HTTP at
    # `/mcp`, so a harness points at the instance it already knows instead of at a second process beside
    # it, and the caller's credential is the router's own `lr-admin-…` token rather than a secret the MCP
    # server holds. `methods=["POST"]` is the only verb with something to do here: stateless mode gives a
    # server-to-client request nowhere to land, so a GET would hold open a stream this router can never
    # fill (measured: it hangs until the client gives up), and DELETE ends a session id the endpoint does
    # not issue. A `Route` with an ASGI endpoint rather than a `Mount`: Mount's regex needs a trailing
    # slash (`/mcp/{path}`), and every MCP client asks for `/mcp` exactly. `include_in_schema=False`
    # because it is not a REST route — `/openapi.json` documents the surface these tools call, and an
    # agent that wants the tools reads `docs/mcp.md` or asks the server itself with `tools/list`.
    app.state.mcp_endpoint = admin_mcp.McpEndpoint(app)
    app.router.routes.append(Route(admin_mcp.MCP_PATH, endpoint=app.state.mcp_endpoint,
                                   methods=["POST"], include_in_schema=False))

    # OpenTelemetry export (#685, ruled option C 2026-12-20). Installed here rather than in the lifespan
    # for one hard reason: the FastAPI instrumentor resolves the global tracer and meter providers the
    # moment it is attached, so a provider installed later would never reach it. Inert unless an
    # `OTEL_EXPORTER_OTLP_*` endpoint is set — see `monitor/otel.py` for why that gate is load-bearing.
    if otel_export.setup_opentelemetry():
        otel_export.instrument(app)

    return app


app = create_app()


def serve() -> None:
    """Start the server. This is what the console entry point does when no subcommand is given."""
    settings = get_settings()
    uvicorn.run(
        "buncha_ai.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        # The tunnel's frame cap (§4) has to be this server's own receive limit (#268). Until now
        # the limit that held was uvicorn's default `ws_max_size`, which happens to equal
        # MAX_MESSAGE_BYTES today: a deployment started with `--ws-max-size 64MB`, or by any harness
        # that sets it, silently removed the documented cap, and the only thing left refusing an
        # oversized frame was the *peer's* own limit — the agent's `max_size` in
        # `buncha_ai_tunnel/client.py:118`, which is not a boundary because a hand-written agent chooses its
        # own framing. Naming the constant here makes the protocol the single source of the limit.
        ws_max_size=MAX_MESSAGE_BYTES,
        # #982: uvicorn's own forwarded-header middleware is off, because #443's rule is the router's.
        # uvicorn ships `proxy_headers=True`, and its `ProxyHeadersMiddleware` rewrites `scope["client"]`
        # from `X-Forwarded-For` whenever the TCP peer is one of `forwarded_allow_ips` — whose default is
        # `127.0.0.1,::1`. It runs before this app sees the request, so behind a same-host proxy (the
        # Caddy and Traefik shapes docs/deployment.md documents) a caller's header would be believed even
        # with `trusted_proxy_cidrs` empty, and the address the IP allow list, the sign-in cap and the
        # ledger key on would be one the caller typed. Measured on uvicorn 0.54.0 against a loopback
        # bind with that list empty: `X-Forwarded-For: 8.8.8.8` reached `net.client_ip` as `8.8.8.8`, and
        # `X-Forwarded-For: unknown` reached it as the string `unknown`; with this flag off both read
        # `127.0.0.1`, which is the peer the caller cannot forge.
        proxy_headers=False,
        # #281: no `server: uvicorn` banner on any response. It is only a software-and-release
        # advertisement, but it is also the header that tells a stranger which software to go hunting
        # for. `access_log` is deliberately left at its default — that log is the operational log and
        # the mechanism #269 is about, so turning the banner off must not silently turn logging off.
        server_header=False,
    )


def run() -> None:
    """The console entry point: start the router, or run one packaged command (#287).

    `packages/router/pyproject.toml` still points `buncha-ai` at this function, and no arguments means
    the server, so the container's `CMD ["buncha-ai"]`, `docker-entrypoint.sh`'s `exec "$@"`, the compose
    healthcheck and every documented invocation behave exactly as they did before the dispatcher existed.
    The command modules are imported inside `dispatch`, so the server's start path pays nothing for them.
    """
    from .cli import dispatch  # local: keeps `import buncha_ai.main` free of the CLI's imports

    code = dispatch(sys.argv[1:])
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    run()
