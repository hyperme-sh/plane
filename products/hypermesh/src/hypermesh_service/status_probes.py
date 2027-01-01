"""Tenant-scoped status observations from the Spanopticon edge."""
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

import os

from hypermesh_service.service_access import require_service
from hypermesh_service.storage_data import transact

router = APIRouter(prefix="/hypermesh/status")
SERVICES = ("fyberlabs", "hypermesh", "brewnix", "s3rch", "gitlab", "erp")


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timestamp: AwareDatetime
    latencyMs: int = Field(strict=True, ge=0, le=120_000)
    httpStatus: int | None = Field(strict=True, ge=100, le=599)
    ok: bool = Field(strict=True)
    status: Literal["operational", "degraded", "down", "unknown"]
    errorCategory: Literal["none", "timeout", "dns", "network", "tls", "http_client",
                           "http_server", "access_required"]


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    probes: dict[str, Probe]

    @field_validator("probes")
    @classmethod
    def complete(cls, probes):
        if probes.keys() != set(SERVICES):
            raise ValueError("Expected one observation for each monitored service")
        now = datetime.now(UTC)
        if any(not now - timedelta(minutes=5) <= p.timestamp <= now + timedelta(seconds=30)
               for p in probes.values()):
            raise ValueError("Observation outside the current collection window")
        return probes


def authorize(request: Request, action: str) -> UUID:
    require_service(request, "svc-status-worker", "spanopticon", f"spanopticon.status.{action}")
    try:
        tenant = UUID(os.getenv("STATUS_SPANOPTICON_TENANT_ID", ""))
    except ValueError:
        raise HTTPException(503, "Invalid STATUS_SPANOPTICON_TENANT_ID") from None
    if not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Status tenant mismatch")
    request.state.tenant_id = tenant
    return tenant


def save(db, tenant: UUID, batch: Batch):
    observed = max(p.timestamp for p in batch.probes.values())
    slot = int(observed.timestamp()) // 300
    db.execute(text("""
        INSERT INTO status_probe_batches (tenant_id, slot, observed_at, probes)
        VALUES (:tenant, :slot, :observed, CAST(:probes AS jsonb))
        ON CONFLICT (tenant_id, slot) DO UPDATE
        SET observed_at = excluded.observed_at, probes = excluded.probes
        WHERE excluded.observed_at > status_probe_batches.observed_at
    """), {"tenant": tenant, "slot": slot, "observed": observed,
           "probes": json.dumps(batch.model_dump(mode="json")["probes"])})
    db.execute(text("""
        DELETE FROM status_probe_batches WHERE tenant_id = :tenant
        AND observed_at < now() - interval '24 hours'
    """), {"tenant": tenant})
    return {"accepted": True}


def history(db, tenant: UUID):
    rows = db.scalars(text("""
        SELECT probes FROM status_probe_batches
        WHERE tenant_id = :tenant AND observed_at >= now() - interval '24 hours'
        ORDER BY slot DESC LIMIT 288
    """), {"tenant": tenant}).all()
    return {"history": {key: [row[key] for row in reversed(rows)] for key in SERVICES}}


@router.post("/probes")
def record(request: Request, batch: Batch):
    tenant = authorize(request, "write")
    return transact(request, tenant, lambda db: save(db, tenant, batch))


@router.get("/probes")
def read(request: Request):
    tenant = authorize(request, "read")
    return transact(request, tenant, lambda db: history(db, tenant))
