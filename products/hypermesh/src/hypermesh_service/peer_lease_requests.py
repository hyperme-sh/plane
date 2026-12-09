"""Persist peer intent while renter identity and settlement are undecided."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import insert, select

from hypermesh_service.peer_handshake import Refused, RequestConflict
from hypermesh_service.peer_inventory import grant_is_live, lease_requests


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["p1_hardware", "p2_loaded_model"]
    class_id: str | None = Field(default=None, min_length=1, max_length=64)
    catalog_id: str | None = Field(default=None, min_length=1, max_length=64)
    reserved_hours: int = Field(ge=1, le=24 * 30, strict=True)

    @model_validator(mode="after")
    def validate_selector(self):
        selector, other = (
            (self.class_id, self.catalog_id) if self.kind == "p1_hardware"
            else (self.catalog_id, self.class_id)
        )
        if selector is None or not selector.strip() or other is not None:
            raise ValueError("Supply only the selector for this lease kind")
        return self


def record_request(inventory, tenant_id, peer_key, idempotency_key, body):
    key = UUID(idempotency_key)
    terms = LeaseRequest.model_validate(body).model_dump(exclude_none=True)
    # The same owner lock serializes grants, revocations and idempotent writes.
    with inventory.transaction(tenant_id) as (session, tenant):
        now = datetime.now(UTC)
        if not grant_is_live(session, tenant, peer_key, "lease.request", now):
            raise Refused("lease.request")
        scope = dict(tenant_id=tenant, public_key=peer_key, idempotency_key=key)
        prior = session.execute(
            select(lease_requests.c.request_id, lease_requests.c.terms).filter_by(**scope)
        ).one_or_none()
        if prior is not None:
            if prior.terms != terms:
                raise RequestConflict("idempotency_key")
            request_id = prior.request_id
        else:
            request_id = uuid4()
            session.execute(insert(lease_requests).values(
                **scope, request_id=request_id, terms=terms, created_at=now,
            ))
    return {"request_id": str(request_id), "status": "pending"}
