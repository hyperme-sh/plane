"""Private Casbin storage for the ACL service. ACL evaluates permissions."""
from contextlib import contextmanager
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from controlplane_events.contracts import validate_event_envelope
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads import AclPolicyUpdatedPayload
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.acl_user_created import UPDATED
from hypermesh_service.data_credentials import ACL_POLICY_READ, ACL_POLICY_WRITE
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/acl/policies", include_in_schema=False)
COLUMNS = "id,ptype,v0,v1,v2,v3,v4,v5"


class Tenant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID


class Change(Tenant):
    actor_sub: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    ptype: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    rule: list[Annotated[str, Field(max_length=255)]] = Field(min_length=1, max_length=6)


@contextmanager
def transaction(request, tenant, *, write):
    engine = database(request, ACL_POLICY_WRITE if write else ACL_POLICY_READ)
    if not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Policy tenant mismatch")
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"), {"id": str(tenant)})
            # All policy writers, including directory delivery, lock this tenant first.
            lock = " FOR UPDATE" if write else " FOR SHARE"
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:id AND is_active" + lock), {"id": tenant}):
                raise HTTPException(403, "Policy tenant unavailable")
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Policy storage unavailable") from None


@router.post("/list")
def policies(body: Tenant, request: Request):
    with transaction(request, body.tenant_id, write=False) as db:
        rows = db.execute(text(f"SELECT {COLUMNS} FROM acl_casbin_rules WHERE tenant_id=:id ORDER BY id"),
                          {"id": body.tenant_id}).mappings().all()
    return result(tenant_id=str(body.tenant_id), rules=[dict(row) for row in rows])


def notify(db, body, row_id, operation):
    tenant = body.tenant_id
    key = f"acl-service:{tenant}:{UPDATED}:{row_id}:{operation}:{body.actor_sub}"
    payload = AclPolicyUpdatedPayload(
        tenant_id=tenant, operation=operation, ptype=body.ptype, actor_sub=body.actor_sub,
        rule_preview=",".join([body.ptype, *body.rule])[:512],
    )
    envelope = ControlPlaneEventEnvelope(service="acl-service", tenant_id=tenant,
                                        event_type=UPDATED, payload=payload.to_envelope_payload())
    validate_event_envelope(envelope)
    params = dict(id=uuid5(NAMESPACE_URL, key), tenant=tenant, body=envelope.model_dump_json())
    if db.scalar(text("""
        INSERT INTO service_outbox(id,tenant_id,envelope) VALUES (:id,:tenant,CAST(:body AS jsonb))
        ON CONFLICT DO NOTHING RETURNING id
    """), params):
        return
    prior = db.scalar(text("SELECT envelope FROM service_outbox WHERE id=:id AND tenant_id=:tenant"), params)
    expected = envelope.model_dump(mode="json")
    if not prior or any(prior.get(k) != expected[k] for k in
                        ("service", "tenant_id", "event_type", "schema_version", "payload")):
        raise HTTPException(409, "Policy notification conflict")


def change(request, body, *, remove):
    values = body.rule + [None] * (6 - len(body.rule))
    params = dict(tenant=body.tenant_id, ptype=body.ptype, **{f"v{i}": v for i, v in enumerate(values)})
    with transaction(request, body.tenant_id, write=True) as db:
        row = db.execute(text(f"""
            SELECT {COLUMNS} FROM acl_casbin_rules WHERE tenant_id=:tenant AND ptype=:ptype
            AND v0 IS NOT DISTINCT FROM :v0 AND v1 IS NOT DISTINCT FROM :v1
            AND v2 IS NOT DISTINCT FROM :v2 AND v3 IS NOT DISTINCT FROM :v3
            AND v4 IS NOT DISTINCT FROM :v4 AND v5 IS NOT DISTINCT FROM :v5
            ORDER BY id LIMIT 1 FOR UPDATE
        """), params).mappings().one_or_none()
        if remove:
            if row is None:
                raise HTTPException(404, "Policy rule not found")
            db.execute(text("DELETE FROM acl_casbin_rules WHERE tenant_id=:tenant AND id=:id"),
                       {"tenant": body.tenant_id, "id": row["id"]})
        elif row is None:
            row = db.execute(text(f"""
                INSERT INTO acl_casbin_rules(tenant_id,ptype,v0,v1,v2,v3,v4,v5)
                VALUES (:tenant,:ptype,:v0,:v1,:v2,:v3,:v4,:v5) RETURNING {COLUMNS}
            """), params).mappings().one()
        notify(db, body, row["id"], "removed" if remove else "added")
    return result(tenant_id=str(body.tenant_id), rule=dict(row))


@router.post("/add")
def add(body: Change, request: Request):
    return change(request, body, remove=False)


@router.post("/remove")
def remove(body: Change, request: Request):
    return change(request, body, remove=True)
