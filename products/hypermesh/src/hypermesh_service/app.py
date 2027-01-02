from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from starlette.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from controlplane_api.exceptions import ForbiddenException, UnauthorizedException
from controlplane_api.logging import configure_logging
from controlplane_api.utils import get_logger
from controlplane_api.config import settings
from controlplane_tenancy.db_session import configure_session_maker
from controlplane_api.service_cors import add_optional_service_cors
from controlplane_api.health import router as health_router
from controlplane_api.version import router as version_router
from controlplane_db.session import normalize_database_url

from hypermesh_service.interfaces.api.bootstrap_routes import router as bootstrap_router, installation_router
from hypermesh_service.interfaces.api.aiuditor_tenancy import router as aiuditor_tenancy_router
from hypermesh_service.interfaces.api.auditor_routes import router as auditor_router
from hypermesh_service.interfaces.api.grant_routes import router as grant_router
from hypermesh_service.interfaces.api.routes import router as hypermesh_gateway
from hypermesh_service.middleware import (
    HypermeshServiceDbMiddleware,
    RevisionHeaderMiddleware,
    stamp_revision,
)
from hypermesh_service.read_cache import (
    InProcessTtlCache,
    resolve_read_cache_max_entries,
    resolve_read_cache_ttl_s,
)
from hypermesh_service.read_headers import PublicReadHeaderMiddleware
from hypermesh_service.pricing_transparency import router as pricing_transparency_router
from hypermesh_service.contract_client import ContractClient, resolve_contract_client
from hypermesh_service.payment_client import PaymentClient, resolve_payment_client, billing_available
from hypermesh_service.payment_succeeded import resolve_payment_consumer
from hypermesh_service.persist import PersistSession, SqlPersistSession, resolve_persist
from hypermesh_service.store import new_seeded_store
from hypermesh_service.updates.source import install_sas_log_redaction, resolve_agent_updates

logger = get_logger(__name__)


async def _join_worker(task: asyncio.Task) -> None:
    # gather distinguishes cancellation of a child from cancellation of this waiter.
    (result,) = await asyncio.gather(task, return_exceptions=True)
    if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
        raise result


def _configure_service_logging() -> None:
    configure_logging()
    service_logger = logging.getLogger("hypermesh_service")
    service_logger.handlers = list(logging.getLogger("api").handlers)
    service_logger.setLevel(logging.INFO)
    # Preserve root collectors (including test capture and telemetry handlers).
    service_logger.propagate = True


def _session_engines(url):
    # Middleware keeps a tenant transaction open across the handler. Give
    # nested transactions an independent pool so outer requests cannot
    # occupy all of their connections. Keep in-memory SQLite on one engine.
    engine = create_async_engine(url)
    outer = create_async_engine(url) if str(url).startswith("postgresql") else engine
    return engine, outer


def create_app(
    *,
    test_event_sink: list | None = None,
    enable_db_middleware: bool = True,
    service_name: str | None = None,
    payment_client: PaymentClient | None = None,
    contract_client: ContractClient | None = None,
    program_client=None,
    persist_session: PersistSession | None = None,
    pricing_client=None,
    accounting=None,
) -> FastAPI:
    svc_name = service_name or settings.service_name
    install_sas_log_redaction()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from hypermesh_service.credential_guard import check_media_configuration
        check_media_configuration(settings)
        billing = billing_available()
        from hypermesh_service.ticket_signing import signing_key
        signing_key()
        if billing:
            from hypermesh_service.domain.money import validate_take_rates

            validate_take_rates()
        from hypermesh_service.processing_fees import configured_processing_fees

        from hypermesh_service.accounting import configured as configure_accounting
        neutral=accounting if accounting is not None else (
            None if payment_client is not None else configure_accounting(database_url=settings.database_url))
        if neutral is None:
            configured_processing_fees()
        _configure_service_logging()
        persist = persist_session or resolve_persist(
            enable_db_middleware, settings.database_url,
        )
        primary_engine = persist.engine if isinstance(persist, SqlPersistSession) else None
        from hypermesh_service.peer_inventory import configured as configure_peers
        app.state.peer_inventory = configure_peers(persist)
        from hypermesh_service.lease_reconciliation import refresh_participants
        store = new_seeded_store(persist)
        # Unavailable participants fail closed until the reconciliation loop retries.
        await refresh_participants(store)
        if isinstance(persist, SqlPersistSession):
            from hypermesh_service.managed_lab_fixture import provision
            provision(store, persist)
        store.accounting=neutral
        from hypermesh_service.accounting import accounting_database_url
        from hypermesh_service.quota_grants import QuotaGrants

        grant_database = accounting_database_url(os.environ, settings.database_url)
        app.state.ai_database = accounting_database_url({}, settings.database_url) if enable_db_middleware else None
        app.state.quota_grants = (
            QuotaGrants(grant_database)
            if neutral is not None and neutral.mode == "internal" and grant_database else None
        )
        from hypermesh_service.meter_sender import configured as configured_meter_sender
        store.meter_sender=configured_meter_sender()
        read_cache = InProcessTtlCache(
            ttl_s=resolve_read_cache_ttl_s(os.environ.get("HYPERMESH_READ_CACHE_TTL_S")),
            max_entries=resolve_read_cache_max_entries(
                os.environ.get("HYPERMESH_READ_CACHE_MAX_ENTRIES")
            ),
        )
        store.read_cache = read_cache
        app.state.hm_persist = persist
        app.state.hm_store = store
        app.state.tunnel_peer_write_lock = asyncio.Lock()
        from hypermesh_service.enrollment_guard import check_at_startup

        app.state.database_guard = check_at_startup(persist, store)
        def background_blocked():
            return bool(app.state.database_guard.blocked)

        guard_stop = asyncio.Event()
        from hypermesh_service.enrollment_guard import recheck_periodically

        guard_task = asyncio.create_task(
            recheck_periodically(app.state, persist, store, guard_stop)
        )
        app.state.hm_read_cache = read_cache
        from controlplane_api.metrics import export_read_cache_samples

        export_read_cache_samples(read_cache)
        if getattr(app.state, "agent_updates", None) is None:
            app.state.agent_updates = resolve_agent_updates()
        logger.info("Hypermesh persist backend: %s", type(persist).__name__)
        from hypermesh_service.fleet_health import run_fleet_health_loop
        from hypermesh_service.persist import MemoryPersistSession
        from hypermesh_service.threshold_suggestions import refresh_series_suggestions

        from hypermesh_service.heartbeat_grace import (
            close_heartbeat_notifications, listen_for_heartbeats, set_process_started_at,
        )

        set_process_started_at(datetime.now(UTC))
        fleet_stop = asyncio.Event()
        fleet_task = asyncio.create_task(run_fleet_health_loop(
            store, fleet_stop, blocked=background_blocked, update_source=getattr(app.state.agent_updates, "source", None),
            refresh_calibration=None if isinstance(persist, MemoryPersistSession) else refresh_series_suggestions,
        ))
        app.state.fleet_health_stop = fleet_stop
        app.state.fleet_health_task = fleet_task
        from hypermesh_service.safety_flags import (
            resolve_safety_flag_store,
            run_safety_retention_loop,
        )

        if getattr(app.state, "safety_flag_store", None) is None:
            app.state.safety_flag_store = resolve_safety_flag_store(persist)
        safety_stop = asyncio.Event()
        if not isinstance(persist, MemoryPersistSession):
            from hypermesh_service.gateway_router_documents import purge_expired_sessions
            app.state.router_expiry_task = asyncio.create_task(purge_expired_sessions(store, safety_stop, background_blocked))
        app.state.safety_retention_stop = safety_stop
        app.state.safety_retention_task = asyncio.create_task(
            run_safety_retention_loop(app.state.safety_flag_store, safety_stop, blocked=background_blocked)
        )
        heartbeat_listen_stop = None
        heartbeat_listen_task = None
        if enable_db_middleware and settings.database_url:
            heartbeat_listen_stop = asyncio.Event()
            heartbeat_listen_task = asyncio.create_task(
                listen_for_heartbeats(settings.database_url, heartbeat_listen_stop)
            )
            app.state.heartbeat_notify_url = settings.database_url
        else:
            app.state.heartbeat_notify_url = None
        app.state.heartbeat_listen_stop = heartbeat_listen_stop
        app.state.heartbeat_listen_task = heartbeat_listen_task
        app.state.payment_client = resolve_payment_client(payment_client)
        from hypermesh_service.lease_heartbeat_loss import run_lease_offline_loop

        offline_stop = asyncio.Event()
        app.state.lease_offline_stop = offline_stop
        # Started below, once persistence and consumers are configured.
        app.state.lease_offline_task = None
        app.state.contract_client = resolve_contract_client(contract_client)
        from hypermesh_service.program_client import resolve_program_client

        app.state.program_client = resolve_program_client(program_client)
        from hypermesh_service.pricing_client import resolve_pricing_client
        from hypermesh_service.pricing_config import (
            pricing_rounds_block_reason,
            pricing_rounds_enabled,
        )
        from hypermesh_service.pricing_round import run_pricing_round_loop

        pricing = resolve_pricing_client(pricing_client)
        app.state.pricing_client = pricing
        pricing_stop = None
        pricing_task = None
        block_reason = pricing_rounds_block_reason()
        if block_reason:
            logger.error(block_reason)
        if pricing_rounds_enabled() and block_reason is None:
            pricing_stop = asyncio.Event()
            pricing_task = asyncio.create_task(
                run_pricing_round_loop(store, pricing, pricing_stop, blocked=background_blocked)
            )
        app.state.pricing_round_stop = pricing_stop
        app.state.pricing_round_task = pricing_task
        engine = outer = None
        if enable_db_middleware:
            engine, outer = _session_engines(normalize_database_url(settings.database_url))
            app.state.request_session_maker = async_sessionmaker(outer, expire_on_commit=False, autoflush=False)
            maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            configure_session_maker(maker)
            app.state.async_engine = engine
            if not background_blocked():
                from hypermesh_service.fleet_reconciliation import restore_test_plans
                from hypermesh_service.benchmark_fixture import reconcile_fixture
                if isinstance(persist, SqlPersistSession):
                    await reconcile_fixture(persist, settings.database_url)
                await restore_test_plans()
            if billing:
                from hypermesh_service.billing_api import configure_billing_engine

                configure_billing_engine(app, engine=primary_engine)

        if test_event_sink is not None:
            store._persist.event_sink = test_event_sink
        else:
            pay_consumer = resolve_payment_consumer(
                store=store,
                database_url=settings.database_url,
                payment=app.state.payment_client,
                blocked=background_blocked,
            ) if billing else None
            if pay_consumer is not None:
                await pay_consumer.start()
                app.state.event_consumer = pay_consumer

        # The sweep stores failure events with their lease transitions.
        app.state.lease_offline_task = asyncio.create_task(
            run_lease_offline_loop(store, app.state.payment_client, offline_stop, blocked=background_blocked)
        )

        from hypermesh_service.lease_reconciliation import run_reconciliation
        reconciliation_stop = asyncio.Event()
        reconciliation_task = None
        if test_event_sink is None:
            reconciliation_task = asyncio.create_task(run_reconciliation(
                store, app.state.payment_client, app.state.contract_client, reconciliation_stop,
                blocked=background_blocked))

        outcome_stop = asyncio.Event()
        outcome_relay = None
        owner_event_relay = None
        auth_relay = None
        budget_relay = None
        membership_relay = None
        ai_relay = None
        listing_relay = None
        meter_relay = None
        if enable_db_middleware and test_event_sink is None:
            from hypermesh_service.lease_outcome_relay import start_lease_outcome_relay

            outcome_relay = start_lease_outcome_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            from hypermesh_service.owner_event_relay import start_owner_event_relay, start_auth_relay
            from hypermesh_service.owner_event_relay import start_budget_relay
            from hypermesh_service.owner_event_relay import start_listing_relay, start_ai_relay
            from hypermesh_service.owner_event_relay import start_membership_relay
            membership_relay = start_membership_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            ai_relay = start_ai_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            listing_relay = start_listing_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            budget_relay = start_budget_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            auth_relay = start_auth_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )
            owner_event_relay = start_owner_event_relay(
                settings.database_url, outcome_stop, blocked=background_blocked, engine=primary_engine,
            )

        if enable_db_middleware and test_event_sink is None and store.meter_sender is not None:
            from hypermesh_service.lease_outcome_relay import run_lease_outcome_relay
            from hypermesh_service.meter_forwarding import relay_batch
            meter_relay=asyncio.create_task(run_lease_outcome_relay(settings.database_url,
                store.meter_sender,outcome_stop,blocked=background_blocked,batch=relay_batch,engine=primary_engine))

        from hypermesh_service.peer_runtime import configured as configure_peer_runtime
        peer_runtime = configure_peer_runtime(app.state.peer_inventory)
        try:
            yield
        finally:
            if peer_runtime is not None:
                await asyncio.to_thread(peer_runtime.close)
            reconciliation_stop.set()
            if reconciliation_task is not None:
                reconciliation_task.cancel()
                await _join_worker(reconciliation_task)
            outcome_stop.set()
            if meter_relay is not None:
                await _join_worker(meter_relay)
            if store.meter_sender is not None:store.meter_sender.close()
            if membership_relay is not None:
                await _join_worker(membership_relay)
            if ai_relay is not None:
                await _join_worker(ai_relay)
            if listing_relay is not None:
                await _join_worker(listing_relay)
            if budget_relay is not None:
                await _join_worker(budget_relay)
            if auth_relay is not None:
                await _join_worker(auth_relay)
            if owner_event_relay is not None:
                await _join_worker(owner_event_relay)
            if outcome_relay is not None:
                await _join_worker(outcome_relay)

            export_read_cache_samples(None)
            guard_stop.set()
            if guard_task is not None:
                guard_task.cancel()
                await _join_worker(guard_task)
            fleet_stop = getattr(app.state, "fleet_health_stop", None)
            fleet_task = getattr(app.state, "fleet_health_task", None)
            if fleet_stop is not None:
                fleet_stop.set()
            if fleet_task is not None:
                fleet_task.cancel()
                await _join_worker(fleet_task)
            safety_stop = getattr(app.state, "safety_retention_stop", None)
            safety_task = getattr(app.state, "safety_retention_task", None)
            if safety_stop is not None:
                safety_stop.set()
            expiry_task = getattr(app.state, "router_expiry_task", None)
            if expiry_task:
                expiry_task.cancel()
                await _join_worker(expiry_task)
            if safety_task is not None:
                safety_task.cancel()
                await _join_worker(safety_task)
            offline_stop = getattr(app.state, "lease_offline_stop", None)
            offline_task = getattr(app.state, "lease_offline_task", None)
            if offline_stop is not None:
                offline_stop.set()
            if offline_task is not None:
                offline_task.cancel()
                await _join_worker(offline_task)
            listen_stop = getattr(app.state, "heartbeat_listen_stop", None)
            listen_task = getattr(app.state, "heartbeat_listen_task", None)
            if listen_stop is not None:
                listen_stop.set()
            if listen_task is not None:
                listen_task.cancel()
                await _join_worker(listen_task)
                await close_heartbeat_notifications()
            pricing_stop = getattr(app.state, "pricing_round_stop", None)
            pricing_task = getattr(app.state, "pricing_round_task", None)
            if pricing_stop is not None:
                pricing_stop.set()
            if pricing_task is not None:
                pricing_task.cancel()
                await _join_worker(pricing_task)
            event_consumer = getattr(app.state, "event_consumer", None)
            if event_consumer is not None:
                await event_consumer.stop()
            agent_updates = getattr(app.state, "agent_updates", None)
            if agent_updates is not None:
                await agent_updates.aclose()
            if neutral is not None and hasattr(neutral.backend,'aclose'):
                await neutral.backend.aclose()
            if outer is not None and outer is not engine:
                await outer.dispose()
            if engine is not None:
                await engine.dispose()
            billing_engine = getattr(app.state, "hm_billing_engine", None)
            if billing_engine is not None and billing_engine is not primary_engine:
                billing_engine.dispose()
            if persist_session is None and isinstance(persist, SqlPersistSession):
                persist.dispose()
            if store.shared_capacity is not None:
                store.shared_capacity.engine.dispose()

    from hypermesh_service.credential_guard import isolate_media_token

    app = FastAPI(
        lifespan=lifespan,
        dependencies=[Depends(isolate_media_token)],
        title="Spanopticon Hypermesh",
        description=(
            "Hypermesh / Hyperme.sh control plane: certified hardware leases (P1) and "
            "certified loaded-model leases (P2). One marketplace tenant. Renters pay "
            "leases with USD card Checkout."
        ),
        version="0.1.0",
    )

    @app.exception_handler(UnauthorizedException)
    async def _unauthorized(_: Request, ex: UnauthorizedException) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"error": ex.message},
        )

    @app.exception_handler(ForbiddenException)
    async def _forbidden(_: Request, ex: ForbiddenException) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": ex.message},
        )

    @app.exception_handler(Exception)
    async def _uncaught(request: Request, exc: Exception) -> JSONResponse | PlainTextResponse:
        """Lease create must not answer with Starlette's plain 500 page."""

        path = request.url.path.rstrip("/")
        if request.method.upper() == "POST" and path.endswith("/hypermesh/leases"):
            logger.exception("hypermesh lease create failed")
            name = type(exc).__name__
            if not name.isidentifier():
                name = "Exception"
            return stamp_revision(
                JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={
                        "detail": "lease create failed",
                        "code": "lease_create_failed",
                        "error": name,
                    },
                )
            )
        return stamp_revision(PlainTextResponse("Internal Server Error", status_code=500))

    def custom_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        from fastapi.openapi.utils import get_openapi

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description or "",
            routes=app.routes,
        )
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        schemes["ApiKeyAuth"] = {
            "type": "apiKey",
            "in": "header",
            "name": "X-Api-Key",
            "description": (
                "Plane operator API key (prefix.secret) plus X-Tenant-ID. "
                "Mint with purpose=service. Gateway validates via "
                "api-keys-service and exchanges to a short-lived JWT "
                "(spanopticon_auth=api_key). Not hm_site_. Not a chat-pasted "
                "or KV-stashed portal JWT."
            ),
        }
        schemes["BearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": (
                "Portal tenant-session JWT (interactive, after switch-tenant) "
                "or gateway-minted API-key exchange JWT with purpose=service. "
                "Tenant claim + X-Tenant-ID must match. Not raw Keycloak. "
                "Not a pasted or KV-stashed portal JWT. Not hm_site_."
            ),
        }
        schemes["SiteMachineToken"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "hm_site_",
            "description": (
                "Authorization: Bearer <spanopticon-machine-site-token>. "
                "Prefix hm_site_. Token site_id is the sole scope."
            ),
        }
        app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi

    # Innermost: the 503 from the database guard still gets revision, CORS
    # and request-metric handling from the middleware added after it.
    from hypermesh_service.enrollment_guard import DatabaseGuardMiddleware

    app.add_middleware(DatabaseGuardMiddleware)
    if enable_db_middleware:
        app.add_middleware(HypermeshServiceDbMiddleware)
    app.add_middleware(PublicReadHeaderMiddleware)
    # Outermost user middleware, so health and lease responses both carry the sha.
    app.add_middleware(RevisionHeaderMiddleware)
    from hypermesh_service.protection_routes import router as protection_review_router
    from controlplane_events.http_consumer import consumer_router
    from hypermesh_service.peer_routes import router as peer_router
    from hypermesh_service.auth_issuance import router as issuance_router
    app.include_router(issuance_router, prefix="/api/v1")
    from hypermesh_service.sea_enrollment import router as sea_router
    app.include_router(sea_router, prefix="/api/v1")
    app.include_router(peer_router, prefix='/api/v1')
    app.include_router(consumer_router(), prefix='/api/v1')
    from hypermesh_service.producer_inbox import router as producer_inbox
    app.include_router(producer_inbox)
    app.include_router(protection_review_router, prefix="/api/v1")
    from hypermesh_service.gateway_control import router as gateway_control_router
    app.include_router(gateway_control_router, prefix="/api/v1")
    from hypermesh_service.gateway_peer_owner import router as gateway_peer_router
    app.include_router(gateway_peer_router, prefix="/api/v1")
    from hypermesh_service.gateway_router_documents import router as router_documents
    app.include_router(router_documents, prefix="/api/v1")
    if billing_available():
        from hypermesh_service.billing_api import router as billing_router

        app.include_router(billing_router, prefix="/api/v1")
    from hypermesh_service.bot_routes import router as bot_router
    from hypermesh_service.squad_routes import router as squad_router
    from hypermesh_service.private_data import router as private_data_router
    from hypermesh_service.operator_ban_api import router as operator_ban_router
    app.include_router(operator_ban_router, prefix="/api/v1")
    from hypermesh_service.credential_source import router as credential_source_router
    from hypermesh_service.acl_journals import router as acl_journals_router
    from hypermesh_service.room_webhooks import router as room_webhooks_router
    from hypermesh_service.conversation_messages import router as conversation_messages_router
    from hypermesh_service.payment_history import router as history_router
    from hypermesh_service.payment_payouts import router as payout_list_router
    from hypermesh_service.payment_usd_status import router as usd_status_router
    from hypermesh_service.payment_usage import router as usage_router
    from hypermesh_service.payment_lease import router as lease_payment_router
    from hypermesh_service.payment_invoice import router as invoice_router
    from hypermesh_service.obligation_read import router as obligation_read_router
    from hypermesh_service.bank_journal import router as bank_journal_router
    from hypermesh_service.capture_journal import router as capture_journal_router
    from hypermesh_service.refund_journal import router as refund_journal_router
    app.include_router(usage_router, prefix="/api/v1")
    app.include_router(lease_payment_router, prefix="/api/v1")
    app.include_router(invoice_router, prefix="/api/v1")
    app.include_router(obligation_read_router, prefix="/api/v1")
    app.include_router(bank_journal_router, prefix="/api/v1")
    app.include_router(capture_journal_router, prefix="/api/v1")
    app.include_router(refund_journal_router, prefix="/api/v1")
    app.include_router(history_router, prefix="/api/v1")
    app.include_router(payout_list_router, prefix="/api/v1")
    app.include_router(usd_status_router, prefix="/api/v1")
    from hypermesh_service.payment_budgets import router as payment_budgets_router
    from hypermesh_service.payment_budgets import readiness_router as budget_readiness_router
    app.include_router(budget_readiness_router, prefix="/api/v1")
    app.include_router(payment_budgets_router, prefix="/api/v1")
    app.include_router(private_data_router, prefix="/api/v1")
    from hypermesh_service.ai_data import router as ai_router
    app.include_router(ai_router, prefix="/api/v1")
    from hypermesh_service.marketplace import router as marketplace_router
    app.include_router(marketplace_router, prefix="/api/v1")
    app.include_router(credential_source_router, prefix="/api/v1")
    app.include_router(acl_journals_router, prefix="/api/v1")
    app.include_router(room_webhooks_router, prefix="/api/v1")
    app.include_router(conversation_messages_router, prefix="/api/v1")
    app.include_router(bot_router, prefix="/api/v1")
    app.include_router(squad_router, prefix="/api/v1")
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(version_router)
    app.include_router(hypermesh_gateway, prefix="/api/v1")
    app.include_router(bootstrap_router, prefix="/api/v1")
    from hypermesh_service.storage_data import router as storage_data_router
    app.include_router(storage_data_router, prefix="/api/v1")
    from hypermesh_service.storage_recovery import router as storage_recovery_router
    from hypermesh_service.social_grants import router as social_grants_router
    app.include_router(social_grants_router, prefix="/api/v1")
    app.include_router(storage_recovery_router, prefix="/api/v1")
    from hypermesh_service.status_probes import router as status_probes_router
    app.include_router(status_probes_router, prefix="/api/v1")
    app.include_router(installation_router, prefix="/api/v1")
    app.include_router(pricing_transparency_router, prefix="/api/v1")
    from hypermesh_service.host_binding_owner import router as binding_owner_router
    app.include_router(binding_owner_router, prefix="/api/v1")
    from hypermesh_service.host_registration import router as registration_router

    app.include_router(registration_router, prefix="/api/v1")
    from hypermesh_service.machine_identity import router as machine_identity_router
    app.include_router(machine_identity_router, prefix="/api/v1")
    from hypermesh_service.browser_crash_grant import router as crash_identity_router
    app.include_router(crash_identity_router, prefix="/api/v1")
    from hypermesh_service.feedback_identity import router as feedback_identity_router
    app.include_router(feedback_identity_router, prefix="/api/v1")
    from hypermesh_service.client_machines import router as client_machine_router
    app.include_router(client_machine_router, prefix="/api/v1")
    from hypermesh_service.client_mesh import router as client_mesh_router
    app.include_router(client_mesh_router, prefix="/api/v1")
    from hypermesh_service.payment_outcome_api import router as payment_outcome_router
    app.include_router(payment_outcome_router, prefix="/api/v1")
    from hypermesh_service.host_management import router as host_management_router

    app.include_router(host_management_router, prefix="/api/v1")
    from hypermesh_service.fleet_management import router as fleet_management_router
    app.include_router(fleet_management_router, prefix="/api/v1")
    from hypermesh_service.private_models.operations import router as model_lifecycle_router, internal as model_operations_router
    app.include_router(model_lifecycle_router, prefix="/api/v1")
    app.include_router(model_operations_router, prefix="/api/v1")
    from hypermesh_service.account_lifecycle import router as account_lifecycle_router
    from hypermesh_service.account_model_erasure import router as account_model_erasure_router
    app.include_router(account_lifecycle_router, prefix="/api/v1")
    app.include_router(account_model_erasure_router, prefix="/api/v1")
    from hypermesh_service.private_models.upload_broker import internal as bounded_upload_router
    app.include_router(bounded_upload_router, prefix="/api/v1")
    from hypermesh_service.private_models.renter import router as private_renter_router
    app.include_router(private_renter_router, prefix="/api/v1")
    from hypermesh_service.private_models.delivery import router as private_delivery_router
    app.include_router(private_delivery_router, prefix="/api/v1")
    from hypermesh_service.private_models.validation import router as private_validation_router
    app.include_router(private_validation_router, prefix="/api/v1")
    from hypermesh_service.private_models.routes import router as private_models_router
    app.include_router(private_models_router, prefix="/api/v1")
    from hypermesh_service.private_models.scan_routes import router as model_scan_router
    app.include_router(model_scan_router, prefix="/api/v1")
    from hypermesh_service.onboarding_tunnel import router as onboarding_router

    app.include_router(onboarding_router, prefix="/api/v1")
    from hypermesh_service.native_certification import router as native_certification_router
    app.include_router(native_certification_router, prefix="/api/v1")
    from hypermesh_service.onboarding_certification import router as certification_onboarding_router
    app.include_router(certification_onboarding_router, prefix="/api/v1")
    from hypermesh_service.lab_qualification import router as lab_qualification_router
    app.include_router(lab_qualification_router, prefix="/api/v1")
    from hypermesh_service.certification_admin import router as certification_admin_router
    app.include_router(certification_admin_router, prefix="/api/v1")
    from hypermesh_service.certification_shape_registry import router as certification_shape_router
    from hypermesh_service.threshold_policy_admin import router as threshold_policy_router
    app.include_router(certification_shape_router, prefix="/api/v1")
    app.include_router(threshold_policy_router, prefix="/api/v1")
    from hypermesh_service.network_health import router as network_health_router
    app.include_router(network_health_router, prefix="/api/v1")
    from hypermesh_service.public_network_health import router as public_network_health_router
    app.include_router(public_network_health_router, prefix="/api/v1")
    from hypermesh_service.lease_health import router as lease_health_router
    app.include_router(lease_health_router, prefix="/api/v1")
    from hypermesh_service.self_use import router as self_use_router
    app.include_router(self_use_router, prefix="/api/v1")
    from hypermesh_service.updates.control import router as software_router
    from hypermesh_service.wire_budget import router as wire_budget_router
    app.include_router(wire_budget_router, prefix="/api/v1")
    from hypermesh_service.acl_lanes import router as acl_lanes_router
    from hypermesh_service.acl_policies import router as acl_policy_router
    from hypermesh_service.user_memberships import router as membership_router
    from hypermesh_service.operator_directory import router as operator_directory_router
    from hypermesh_service.operator_peers import router as operator_peers_router
    from hypermesh_service.group_creation import router as group_creation_router
    from hypermesh_service.organization_directory import router as organization_directory_router
    from hypermesh_service.organization_memberships import router as organization_memberships_router
    from hypermesh_service.wallet_bindings import router as wallet_router
    from hypermesh_service.organization_links import router as organization_links_router
    from hypermesh_service.group_directory import router as group_directory_router
    from hypermesh_service.tenant_directory import router as tenant_directory_router
    from hypermesh_service.acl_user_created import router as acl_created_router
    from hypermesh_service.stream_reservations import router as stream_router
    app.include_router(acl_lanes_router, prefix="/api/v1")
    app.include_router(acl_policy_router, prefix="/api/v1")
    app.include_router(membership_router, prefix="/api/v1")
    app.include_router(operator_directory_router, prefix="/api/v1")
    app.include_router(operator_peers_router, prefix="/api/v1")
    app.include_router(group_creation_router, prefix="/api/v1")
    app.include_router(organization_directory_router, prefix="/api/v1")
    app.include_router(organization_memberships_router, prefix="/api/v1")
    app.include_router(wallet_router, prefix="/api/v1")
    app.include_router(organization_links_router, prefix="/api/v1")
    app.include_router(group_directory_router, prefix="/api/v1")
    app.include_router(tenant_directory_router, prefix="/api/v1")
    app.include_router(acl_created_router, prefix="/api/v1")
    app.include_router(stream_router, prefix="/api/v1")
    app.include_router(software_router, prefix="/api/v1")
    from hypermesh_service.sustained_certification import router as sustained_router
    app.include_router(sustained_router, prefix="/api/v1")
    from hypermesh_service.lab_hosts import router as lab_hosts_router
    app.include_router(lab_hosts_router, prefix="/api/v1")
    app.include_router(auditor_router, prefix="/api/v1")
    app.include_router(aiuditor_tenancy_router, prefix="/api/v1")
    app.include_router(grant_router, prefix="/api/v1")
    from hypermesh_service.interfaces.api.quota_grant_routes import router as quota_grant_router
    app.include_router(quota_grant_router, prefix="/api/v1")
    from hypermesh_service.api_keys import no_store, router as api_keys_router
    app.include_router(api_keys_router, prefix="/api/v1")
    from hypermesh_service.key_closure import router as key_closure_router
    app.include_router(key_closure_router, prefix="/api/v1", dependencies=[Depends(no_store)])
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test":
        from hypermesh_service.startup_owners import router as startup_router
        from hypermesh_service.capacity_readiness import router as capacity_router
        app.include_router(capacity_router, prefix="/api/v1")
        app.include_router(startup_router, prefix="/api/v1")
    from hypermesh_service.safety_flags import router as safety_flags_router

    app.include_router(safety_flags_router, prefix="/api/v1")
    add_optional_service_cors(
        app,
        env_var="HYPERMESH_SERVICE_CORS_ORIGINS",
        default_origins=(
            "https://hyperme.sh,https://www.hyperme.sh,https://test.hyperme.sh,"
            "https://chat.test.hyperme.sh,http://localhost:3000,http://127.0.0.1:3000,"
            "http://localhost:5173,http://127.0.0.1:5173"
        ),
    )
    logger.info(
        "Hypermesh service: health + /api/v1/hypermesh + /api/v1/auditor + /api/v1/grants + optional CORS"
    )
    from controlplane_api.metrics import install_http_metrics

    install_http_metrics(app)
    # The metrics branch rebases onto this app and calls
    # install_http_metrics here. Keep the in-process read cache in the
    # lifespan above that call. v0 does not subscribe to listing changes.
    return app


app = create_app()
