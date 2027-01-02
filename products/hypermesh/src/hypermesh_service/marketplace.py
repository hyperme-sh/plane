"""Marketplace owns seller authorization. Plane binds each operation to one tenant."""
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from controlplane_events.outbox import enqueue
from controlplane_events.payloads import ListingCreatedEvent
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.service_access import require_service

router = APIRouter(
    prefix="/hypermesh/internal/marketplace/{tenant}/listings",
    dependencies=[Security(HTTPBearer(scheme_name="MarketplaceService", auto_error=False))],
)


class Quantity(BaseModel):
    amount: int = Field(strict=True, ge=1, le=2**63 - 1)
    unit: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")


class Listing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=512)
    description: str = Field(default="", max_length=32768)
    listing_type: Literal["plugin", "agent", "config", "hardware"]
    price_type: Literal["free", "one_time", "subscription", "usage"]
    price_amount: int | None = Field(default=None, ge=0)
    metadata: dict = Field(default_factory=dict)
    is_public: bool = False
    required_attribute: str | None = Field(default=None, min_length=1, max_length=128)
    accounting_quantity: Quantity | None = None


class CreateListing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    seller_id: UUID
    listing: Listing


class StoredListing(Listing):
    tenant_id: UUID
    id: UUID
    seller_id: UUID


class Page(BaseModel):
    items: list[StoredListing]
    total: int


def scope(request: Request, tenant: UUID):
    require_service(request, "svc-marketplace", "plane", "plane.marketplace.listings")
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Persistence unavailable")
    if not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Tenant mismatch")
    return engine


@contextmanager
def transaction(engine, tenant):
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:scope,true)"),
                       {"scope": str(tenant)})
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Marketplace persistence unavailable") from None


@router.post("", status_code=201)
def create(tenant: UUID, body: CreateListing, engine=Depends(scope)) -> StoredListing:
    if not body.seller_id.int or not body.operation_id.int:
        raise HTTPException(422, "Seller and operation required")
    values = dict(tenant=tenant, seller=body.seller_id, op=body.operation_id,
                  listing=body.listing.model_dump(mode="json"), id=uuid4())
    with transaction(engine, tenant) as db:
        identifier = db.scalar(text("""
            INSERT INTO plane_marketplace_listings(tenant_id,id,seller_id,operation_id,listing)
            VALUES (:tenant,:id,:seller,:op,:listing)
            ON CONFLICT (tenant_id,seller_id,operation_id) DO NOTHING RETURNING id
        """).bindparams(bindparam("listing", type_=JSONB)), values)
        if identifier is None:
            identifier = db.scalar(text("""
                SELECT id FROM plane_marketplace_listings
                WHERE tenant_id=:tenant AND seller_id=:seller AND operation_id=:op
                  AND listing=:listing
            """).bindparams(bindparam("listing", type_=JSONB)), values)
            if identifier is None:
                raise HTTPException(409, "Operation reused with different listing")
        else:
            db.execute(text("INSERT INTO service_tenants VALUES (:tenant) ON CONFLICT DO NOTHING"),
                       {"tenant": tenant})
            event = ListingCreatedEvent(
                listing_id=identifier, tenant_id=tenant, seller_id=body.seller_id,
                title=body.listing.title, type=body.listing.listing_type,
            ).wrap_envelope(service="marketplace-service", tenant_uuid=tenant,
                            correlation_id=str(identifier))
            enqueue(db, event, event_id=uuid5(
                NAMESPACE_URL, f"marketplace-service:{tenant}:{identifier}:listing.created.v1"
            ))
        return StoredListing(id=identifier, tenant_id=tenant, seller_id=body.seller_id,
                             **values["listing"])


def stored(row):
    return StoredListing(id=row.id, tenant_id=row.tenant_id, seller_id=row.seller_id,
                         **row.listing)


@router.get("/{listing_id}")
def get(tenant: UUID, listing_id: UUID, engine=Depends(scope)) -> StoredListing:
    with transaction(engine, tenant) as db:
        row = db.execute(text("""
            SELECT id,tenant_id,seller_id,listing FROM plane_marketplace_listings
            WHERE tenant_id=:tenant AND id=:id
        """), {"tenant": tenant, "id": listing_id}).first()
        if row is None:
            raise HTTPException(404, "Listing not found")
        return stored(row)


@router.get("")
def browse(tenant: UUID, public_only: bool = False, seller: UUID | None = None,
           listing_type: str | None = None, limit: int = Query(50, ge=1, le=500),
           offset: int = Query(0, ge=0), engine=Depends(scope)) -> Page:
    params = dict(tenant=tenant, seller=seller, kind=listing_type,
                  public=public_only, limit=limit, offset=offset)
    filters = """
        FROM plane_marketplace_listings WHERE tenant_id=:tenant
        AND (CAST(:seller AS uuid) IS NULL OR seller_id=:seller)
        AND (CAST(:kind AS text) IS NULL OR listing->>'listing_type'=:kind)
        AND (NOT :public OR listing->>'is_public'='true')
    """
    with transaction(engine, tenant) as db:
        total = db.scalar(text("SELECT count(*) " + filters), params)
        rows = db.execute(text("SELECT id,tenant_id,seller_id,listing " + filters +
                               " ORDER BY created_at DESC,id LIMIT :limit OFFSET :offset"), params)
        return Page(total=total, items=[stored(row) for row in rows])
