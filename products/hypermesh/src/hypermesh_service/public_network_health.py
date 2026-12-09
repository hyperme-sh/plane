"""Public availability for the configured marketplace network."""

import logging
from datetime import UTC, datetime
from typing import Literal

from controlplane_tenancy.db_session import get_db_session
from fastapi import APIRouter, HTTPException, Request
from prometheus_client import Counter
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.network_health import hosts
from hypermesh_service.seed import MARKETPLACE_TENANT_ID

PUBLIC_NETWORK_HEALTH_PATH = "/api/v1/hypermesh/network-health"
logger = logging.getLogger(__name__)
READ_FAILURES = Counter(
    "hypermesh_public_network_health_read_failures_total",
    "Failed reads of the public network health source",
)
router = APIRouter(tags=["network-health"])


class PublicNetworkHealth(BaseModel):
    availability: Literal["available", "unavailable", "unknown"] = "unknown"
    freshness: Literal["fresh", "unknown"] = "unknown"
    observed_at: datetime | None = None


@router.get(
    "/hypermesh/network-health",
    response_model=PublicNetworkHealth,
    openapi_extra={"security": []},
    description=(
        "Observations from enrolled marketplace hosts that are selling and free of holds. "
        "At least one host must have reported within the configured heartbeat window "
        "(180 seconds by default). Available means at least one of those hosts is "
        "reporting without a recent sync failure. Observation time is rounded down to a minute."
    ),
)
async def public_network_health(request: Request) -> PublicNetworkHealth:
    if request.query_params:
        raise HTTPException(400, "Network health does not accept query parameters")

    try:
        session = get_db_session()
    except RuntimeError:
        READ_FAILURES.inc()
        logger.warning("Public network health database session unavailable")
        return PublicNetworkHealth()
    try:
        async with session.begin_nested():
            status = await hosts(session, MARKETPLACE_TENANT_ID, datetime.now(UTC), public_only=True)
    except SQLAlchemyError as exc:
        READ_FAILURES.inc()
        logger.warning("Public network health database read failed",
                       extra={"error_type": type(exc).__name__})
        return PublicNetworkHealth()

    if not (status["active"] or status["unreachable"]):
        return PublicNetworkHealth()
    return PublicNetworkHealth(
        availability="available" if status["active"] else "unavailable",
        freshness="fresh",
        observed_at=status["last_observed_at"].replace(second=0, microsecond=0),
    )
