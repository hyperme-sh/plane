"""Organization keys. Authority is checked for each mutation and credential use."""
import asyncio
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from controlplane_identity.configuration import api_keys_internal_tokens
from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import key_authority as authority
from hypermesh_service.key_schemas import (
    ApiKeyCreateRequest, ApiKeyCreatedResponse, ApiKeyRenameRequest, ApiKeyResponse,
    InternalTouchRequest, InternalValidateRequest, InternalValidateResponse,
)


def verifier(secret, prefix):
    # Each generated 256-bit secret has an independent, unique public prefix.
    return hashlib.pbkdf2_hmac("sha256", secret.encode(), prefix.encode(), 600_000).hex()


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(no_store)])


def tenant(request: Request) -> UUID:
    values = request.headers.getlist("X-Tenant-ID")
    try:
        if len(values) == 1:
            return UUID(values[0])
    except ValueError:
        pass
    raise HTTPException(400, "X-Tenant-ID required")


def actor(request: Request):
    headers = request.headers.getlist("Authorization")
    if len(headers) != 1 or not headers[0].startswith("Bearer "):
        raise HTTPException(401, "Tenant session required")
    claims = try_decode_tenant_session_jwt(headers[0][7:])
    selection = authority.selected(claims, tenant(request), (claims or {}).get("sub"))
    if selection.scope_kind != "organization":
        raise HTTPException(403, "Organization required")
    return selection


def internal(request: Request):
    values = request.headers.getlist("X-Internal-Token")
    tokens = api_keys_internal_tokens()
    if (len(values) != 1 or not tokens or not tokens[0] or not any(
        token and secrets.compare_digest(values[0].encode(), token.encode()) for token in tokens
    )):
        raise HTTPException(401, "Invalid internal token")


@contextmanager
def transaction(request, tid):
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Persistence unavailable")
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(tid)})
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Key persistence unavailable") from None


def binding(selection):
    return dict(tenant=selection.tenant_id, org=selection.organization_id,
                network=selection.network_id, owner=selection.subject,
                generation=selection.generation, manifest=selection.manifest_sha256)


VISIBLE = """
    tenant_id=:tenant AND organization_id=:org AND network_id=:network
    AND (:admin OR created_by_sub=:owner)
"""
PUBLIC = """id, tenant_id, key_prefix, organization_id, name, scopes, created_at,
            revoked_at, purpose, last_used_at, expires_at"""


def public(row):
    return ApiKeyResponse(**{key: value.isoformat() if isinstance(value, datetime) else value
                             for key, value in row.items() if key in ApiKeyResponse.model_fields})


def discovery(request, tenant_id=None):
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        return []
    query = """
        SELECT tenant_id, organization_id, fingerprint, CASE WHEN purpose='ir' THEN 'ir' ELSE 'renter' END,
               revoked_at IS NOT NULL OR expires_at <= now() AS inactive
        FROM api_key_discovery
    """
    if tenant_id is not None:
        query += " WHERE tenant_id=:tenant"
    try:
        with engine.connect() as db:
            return db.execute(text(query), {"tenant": tenant_id}).all()
    except SQLAlchemyError:
        raise HTTPException(503, "Key discovery unavailable") from None


def scoped_discovery(request, store, tid=None):
    from hypermesh_service.domain.models import OrganizationKeyEntry

    projected, revoked, active = set(), set(), []
    for tenant, org, fingerprint, kind, inactive in discovery(request, tid):
        projected.add(fingerprint)
        if inactive or fingerprint in store.revoked_key_fingerprints_for(tenant):
            revoked.add(fingerprint)
        else:
            active.append(OrganizationKeyEntry(
                tenant_id=tenant, organization_id=org, fingerprint=fingerprint, kind=kind
            ))
    return projected, revoked, active


def ticket_registry(request, store, tid):
    projected, revoked, active = scoped_discovery(request, store, tid)
    revoked.update(store.revoked_key_fingerprints_for(tid))
    # Even overlapping legacy registrations must not upgrade a scoped key.
    renter = set(store.renter_key_fingerprints_for(tid)) - revoked - projected
    ir = set(store.ir_key_fingerprints_for(tid)) - revoked - projected
    return sorted(renter), sorted(ir), sorted(revoked), active


def gateway_index(request, store):
    projected, _, active = scoped_discovery(request, store)
    legacy = [entry for entry in store.renter_key_index() if entry[1] not in projected]
    return legacy, active


@router.post("/api-keys", status_code=201)
async def create(request: Request, body: ApiKeyCreateRequest, selection=Depends(actor),
                 idempotency_key: UUID | None = Header(None)) -> ApiKeyCreatedResponse:
    # Organization keys must never become tenant-wide fleet credentials.
    if body.purpose != "renter" or body.scopes:
        raise HTTPException(403, "Only organization renter keys without extra scopes are supported")
    if body.expires_at is not None and body.expires_at <= datetime.now(UTC):
        raise HTTPException(422, "Future expiry required")
    await authority.authorize(selection, "mint", purpose=body.purpose, scopes=body.scopes)
    prefix, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
    raw = f"{prefix}.{secret}"
    hashed = await asyncio.to_thread(verifier, secret, prefix)
    params = dict(**binding(selection), id=uuid4(), prefix=prefix, hashed=hashed,
                  fingerprint=hashlib.sha256(raw.encode()).hexdigest(), name=body.name,
                  purpose=body.purpose, scopes=json.dumps(body.scopes), expires=body.expires_at,
                  issuance=idempotency_key)
    from hypermesh_service.key_closure import require_open
    with transaction(request, selection.tenant_id) as db:
        require_open(db, selection.tenant_id, selection.subject)
        row = db.execute(text(f"""
            INSERT INTO api_keys(id,tenant_id,organization_id,network_id,created_by_sub,
                scope_generation,scope_manifest_sha256,key_prefix,secret_hash,key_fingerprint,
                name,purpose,scopes,expires_at,issuance_id)
            VALUES (:id,:tenant,:org,:network,:owner,:generation,:manifest,:prefix,:hashed,
                    :fingerprint,:name,:purpose,CAST(:scopes AS jsonb),:expires,:issuance)
            ON CONFLICT DO NOTHING RETURNING {PUBLIC}, key_fingerprint
        """), params).mappings().one_or_none()
        if row is None:
            raise HTTPException(409, "Key already issued")
    return ApiKeyCreatedResponse(**public(row).model_dump(), api_key=raw, secret_plaintext=raw)


@router.get("/api-keys")
async def listing(request: Request, selection=Depends(actor)) -> list[ApiKeyResponse]:
    grant = await authority.authorize(selection, "read")
    with transaction(request, grant.tenant_id) as db:
        rows = db.execute(text(f"SELECT {PUBLIC} FROM api_keys WHERE {VISIBLE} ORDER BY created_at DESC"),
                          dict(**binding(grant), admin=grant.org_admin)).mappings()
        return [public(row) for row in rows]


async def change(request, key_id, selection, body=None):
    grant = await authority.authorize(selection, "read")
    params = dict(**binding(grant), admin=grant.org_admin, id=key_id)
    where = VISIBLE + " AND id=:id"
    with transaction(request, grant.tenant_id) as db:
        row = db.execute(text(f"SELECT purpose, scopes FROM api_keys WHERE {where}"),
                         params).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Key unavailable")
    current = await authority.authorize(selection, "manage", **row)
    params["admin"] = current.org_admin
    assignment = "revoked_at=coalesce(revoked_at, now())"
    if body is not None:
        assignment = "name=:name"
        params["name"] = body.name
    with transaction(request, grant.tenant_id) as db:
        updated = db.execute(text(f"""
            UPDATE api_keys SET {assignment} WHERE {where} RETURNING {PUBLIC}, key_fingerprint
        """), params).mappings().one_or_none()
        if updated is None:
            raise HTTPException(404, "Key unavailable")
    return public(updated)


@router.patch("/api-keys/{key_id}")
async def rename(request: Request, key_id: UUID, body: ApiKeyRenameRequest,
                 selection=Depends(actor)) -> ApiKeyResponse:
    return await change(request, key_id, selection, body)


@router.delete("/api-keys/{key_id}", status_code=204)
async def revoke(request: Request, key_id: UUID, selection=Depends(actor)):
    await change(request, key_id, selection)


ACTIVE = """
    tenant_id=:tenant AND revoked_at IS NULL AND organization_id IS NOT NULL
    AND purpose='renter' AND scopes=CAST('[]' AS jsonb)
    AND (expires_at IS NULL OR expires_at > clock_timestamp())
    AND NOT EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=created_by_sub)
    AND NOT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=created_by_sub)
"""


async def use(request, tid, *, raw=None, key_id=None):
    # Renter exchange must never fall back to tenant-wide lease access.
    if os.environ.get("USER_SCOPED_AUTHORITY_REQUIRED") != "1":
        return None
    params = dict(tenant=tid)
    if raw is not None:
        prefix, _, secret = raw.partition(".")
        if not prefix or not secret or len(secret.encode()) > 72:
            return None
        params["prefix"] = prefix
        condition = "key_prefix=:prefix"
    else:
        condition = "id=:id"
        params["id"] = key_id
    with transaction(request, tid) as db:
        row = db.execute(text(f"SELECT * FROM api_keys WHERE {ACTIVE} AND {condition}"),
                         params).mappings().one_or_none()
    if row is None or row["purpose"] != "renter" or row["scopes"] != []:
        return None
    if raw is not None:
        if not secrets.compare_digest(hashlib.sha256(raw.encode()).hexdigest(), row["key_fingerprint"]):
            return None
        if not secrets.compare_digest(await asyncio.to_thread(verifier, secret, prefix), row["secret_hash"]):
            return None
    selection = authority.Selection(tid, row["organization_id"], row["network_id"], "organization",
                                    row["created_by_sub"], row["scope_generation"], row["scope_manifest_sha256"])
    try:
        await authority.authorize(selection, "use", purpose=row["purpose"], scopes=row["scopes"])
    except HTTPException as exc:
        if exc.status_code == 403:
            return None
        raise
    with transaction(request, tid) as db:
        stamped = db.scalar(text(f"""
            UPDATE api_keys SET last_used_at=clock_timestamp()
            WHERE {ACTIVE} AND id=:id AND key_fingerprint=:fingerprint RETURNING id
        """), dict(tenant=tid, id=row["id"], fingerprint=row["key_fingerprint"]))
    return row if stamped else None


@router.post("/internal/validate", dependencies=[Depends(internal)])
async def validate(request: Request, body: InternalValidateRequest) -> InternalValidateResponse:
    if "X-Tenant-ID" in request.headers and tenant(request) != body.tenant_id:
        raise HTTPException(403, "Tenant differs")
    row = await use(request, body.tenant_id, raw=body.api_key)
    if row is None:
        return InternalValidateResponse(valid=False)
    return InternalValidateResponse(valid=True, key_id=row["id"], tenant_id=row["tenant_id"],
                                    organization_id=row["organization_id"], scope_kind="organization",
                                    purpose=row["purpose"], scopes=row["scopes"])


@router.post("/internal/touch", status_code=204, dependencies=[Depends(internal)])
async def touch(request: Request, body: InternalTouchRequest):
    await use(request, tenant(request), key_id=body.key_id)
