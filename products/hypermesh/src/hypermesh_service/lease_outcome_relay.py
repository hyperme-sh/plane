"""Deliver committed lease facts from service_outbox to the payment owner.

Payment owns obligations. This process only forwards the plane's atomic lease
facts over HTTP and marks a row delivered after the owner commits it. The
relay stays idle until a destination and producer token are configured.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def destination_url() -> str:
    explicit = os.environ.get('HYPERMESH_LEASE_OUTCOME_URL', '').strip()
    if explicit:
        return explicit
    from hypermesh_service.payment_client import provider_base_url
    base = provider_base_url()
    return f'{base}/api/v1/payments/internal/lease-outcomes' if base else ''


def producer_token() -> str:
    path = os.environ.get('HYPERMESH_EVENT_PRODUCER_TOKEN_FILE', '').strip()
    if path:
        return Path(path).read_text().strip()
    return os.environ.get('HYPERMESH_EVENT_PRODUCER_TOKEN', '').strip()


def configured_sender():
    url, token = destination_url(), producer_token()
    if not url or not token:
        return None
    from controlplane_events.http_relay import HttpEventSender
    try:
        return HttpEventSender(url, token)
    except ValueError:
        logger.error('lease outcome destination is not a usable HTTP endpoint')
        return None


def relay_lease_batch(engine, tenant_id, sender, *, limit=100):
    """Claim only payment-bound facts, leaving other owner events untouched."""
    from sqlalchemy import text
    from controlplane_events.contracts import validate_event_envelope
    from controlplane_events.envelope import ControlPlaneEventEnvelope
    from controlplane_events.payloads.lease_outcome import LEASE_OUTCOME_V1

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                   {'tenant': str(tenant_id)})
        rows = db.execute(text("""
            SELECT id, envelope FROM service_outbox
            WHERE tenant_id = :tenant AND delivered_at IS NULL
              AND envelope->>'event_type' = :event_type
              AND envelope->>'service' = 'hypermesh-plane'
            ORDER BY created_at, id LIMIT :limit FOR UPDATE SKIP LOCKED
        """), {'tenant': tenant_id, 'event_type': LEASE_OUTCOME_V1, 'limit': limit}).all()
        for event_id, payload in rows:
            envelope = ControlPlaneEventEnvelope.model_validate(payload)
            validate_event_envelope(envelope)
            if envelope.tenant_id != tenant_id:
                raise ValueError('lease outcome tenant differs from envelope')
            sender(event_id, envelope)
            db.execute(text('UPDATE service_outbox SET delivered_at=now() WHERE id=:id'),
                       {'id': event_id})
        return len(rows)


async def run_lease_outcome_relay(database_url: str, sender, stop, *, rounds: int | None = None, blocked=lambda: False, batch=None, engine=None) -> None:
    from sqlalchemy import create_engine, text
    from controlplane_events.store import normalize_sync_url
    from hypermesh_service.database_budget import pool_options

    owns_engine = engine is None
    if owns_engine:
        engine = create_engine(normalize_sync_url(database_url), pool_pre_ping=True, **pool_options(1))
    batch = batch or relay_lease_batch
    completed = 0
    failures = {}
    ready_at = {}

    class GuardBlocked(Exception):
        pass

    def guarded_send(event_id, envelope):
        if blocked():
            raise GuardBlocked()
        sender(event_id, envelope)
        if blocked():
            # Raising inside relay_batch rolls back acknowledgements. The
            # receiver deduplicates the same event ID when delivery resumes.
            raise GuardBlocked()

    def deliver_round():
        if blocked():
            return
        with engine.connect() as db:
            tenants = db.scalars(text('SELECT tenant_id FROM service_tenants ORDER BY tenant_id')).all()
        for tenant in tenants:
            if stop.is_set() or blocked():
                return
            if ready_at.get(tenant, 0) > time.monotonic():
                continue
            try:
                batch(engine, tenant, guarded_send)
            except GuardBlocked:
                return
            except Exception:
                # A failed delivery rolls back its tenant batch. Keep other
                # tenants moving and retain bounded backoff across rounds.
                attempt = min(failures.get(tenant, 0) + 1, 7)
                failures[tenant] = attempt
                ready_at[tenant] = time.monotonic() + min(60, 2 ** (attempt - 1))
                logger.warning('lease outcome delivery delayed for tenant %s', tenant)
            else:
                failures.pop(tenant, None)
                ready_at.pop(tenant, None)
        for tenant in set(failures) - set(tenants):
            failures.pop(tenant, None)
            ready_at.pop(tenant, None)
    try:
        while not stop.is_set() and (rounds is None or completed < rounds):
            try:
                await asyncio.to_thread(deliver_round)
            except Exception:
                logger.warning('lease outcome relay unavailable; retrying')
            completed += 1
            if rounds is not None and completed >= rounds:
                return
            try:
                await asyncio.wait_for(stop.wait(), timeout=2)
                return
            except TimeoutError:
                pass
    finally:
        if owns_engine:
            engine.dispose()


def start_lease_outcome_relay(database_url: str | None, stop, *, blocked=lambda: False, engine=None):
    if not (database_url or '').strip():
        return None
    sender = configured_sender()
    if sender is None:
        return None
    logger.info('starting lease outcome delivery relay')
    return asyncio.create_task(run_lease_outcome_relay(database_url, sender, stop, blocked=blocked, engine=engine))
