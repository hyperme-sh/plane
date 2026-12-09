"""Payment notifications wake authenticated owner reconciliation."""

from __future__ import annotations

import logging

from collections.abc import Awaitable, Callable
from typing import Any
from sqlalchemy.ext.asyncio import create_async_engine

from controlplane_api.event_types import PAYMENT_SUCCEEDED_V3
from controlplane_events.payloads.payment_events import PaymentSucceededPayload

from hypermesh_service.leases import apply_payment_succeeded
from hypermesh_service.payment_client import PaymentClient
from hypermesh_service.store import HypermeshStore

logger = logging.getLogger(__name__)


def _payment_routes(
    store: HypermeshStore,
    payment: PaymentClient | None = None,
    blocked: Callable[[], bool] | None = None,
) -> dict[str, tuple[type[PaymentSucceededPayload], Callable[..., Awaitable[None]]]]:
    async def on_payment_succeeded(
        _envelope: Any, payload: PaymentSucceededPayload, event_id=None
    ) -> None:
        if blocked is not None and blocked():
            raise RuntimeError("database guard blocked; payment remains pending")
        await apply_payment_succeeded(store, payload, payment)
        if blocked is not None and blocked():
            raise RuntimeError(
                "database guard blocked; payment receipt remains pending"
            )

    return {PAYMENT_SUCCEEDED_V3: (PaymentSucceededPayload, on_payment_succeeded)}


def build_payment_succeeded_consumer(
    database_url: str,
    store: HypermeshStore,
    payment: PaymentClient | None = None,
    blocked: Callable[[], bool] | None = None,
):
    """Authenticated HTTP delivery with a transaction-bound owner inbox."""

    from controlplane_events.http_consumer import HttpRoutingConsumer
    from controlplane_events.store import normalize_async_url
    from hypermesh_service.database_budget import INBOX_CONNECTIONS, pool_options

    consumer = HttpRoutingConsumer(database_url, _payment_routes(store, payment, blocked))
    # The pinned consumer constructs a lazy engine but does not open a connection
    # until start(). Keep the inbox separate from SQL used by its own handler.
    consumer.engine = create_async_engine(
        normalize_async_url(database_url), pool_pre_ping=True, **pool_options(INBOX_CONNECTIONS),
    )
    return consumer


def resolve_payment_consumer(
    *, store, database_url=None, payment=None, blocked=None
):
    """HTTP wake-ups only; periodic owner reconciliation also works without them."""
    if database_url:
        return build_payment_succeeded_consumer(database_url, store, payment, blocked)
    return None
