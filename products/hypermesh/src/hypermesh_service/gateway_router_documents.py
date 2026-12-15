"""Bounded session documents shared by replicas of the same registered Gateway."""

import asyncio
import json
import logging
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import text

from hypermesh_service.lab_hosts import transaction
from hypermesh_service.safety_flags import _require_gateway

router = APIRouter(prefix="/hypermesh/gateway/router-documents", tags=["gateway-control"])
DocumentKey = Annotated[str, Path(pattern=r"^(caller-[a-f0-9]{64}|cache|audit)$")]
SELECTED = "tenant_id=:tenant AND gateway_id=:gateway AND document_key=:key"
ALIVE = "expires_at > now()"
MAX_CALLERS = 128


class DocumentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: UUID | None
    document: dict


@router.get("/{key}")
async def get_document(request: Request, response: Response, key: DocumentKey):
    gateway = _require_gateway(request)
    response.headers["Cache-Control"] = "no-store"
    async with transaction(gateway.tenant_id) as db:
        query = text(f"SELECT revision, document FROM gateway_router_documents WHERE {SELECTED} AND {ALIVE}")
        row = (await db.execute(query, {"tenant": gateway.tenant_id, "gateway": gateway.id, "key": key})).mappings().first()
    return dict(row) if row else {"revision": None, "document": {}}


async def read_update(request: Request, limit: int) -> DocumentUpdate:
    # Allow bounded JSON framing in addition to the document itself.
    wire_limit = limit + 65536
    size = request.headers.get("Content-Length")
    if size is not None:
        if not size.isascii() or not size.isdecimal() or len(size) > 20:
            raise HTTPException(400, "Invalid Content-Length")
        if int(size) > wire_limit:
            raise HTTPException(413, "Router document is too large")
    data = bytearray()
    async for chunk in request.stream():
        if len(chunk) > wire_limit - len(data):
            raise HTTPException(413, "Router document is too large")
        data.extend(chunk)
    try:
        return DocumentUpdate.model_validate_json(data)
    except ValidationError:
        raise HTTPException(422, "Invalid router document update") from None


@router.put("/{key}", openapi_extra={"requestBody": {
    "required": True, "content": {"application/json": {"schema": DocumentUpdate.model_json_schema()}},
}})
async def put_document(request: Request, response: Response, key: DocumentKey):
    gateway = _require_gateway(request)
    response.headers["Cache-Control"] = "no-store"
    limit = 9 * 1024 * 1024 if key == "cache" else 1024 * 1024
    body = await read_update(request, limit)
    try:
        payload = json.dumps(body.document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, OverflowError):
        raise HTTPException(422, "Invalid router document update") from None
    if len(payload.encode()) > limit:
        raise HTTPException(413, "Router document is too large")
    params = {"tenant": gateway.tenant_id, "gateway": gateway.id, "key": key,
              "document": payload, "revision": uuid4()}
    async with transaction(gateway.tenant_id) as db:
        # Serialize new callers with the quota check and writes with the revision comparison.
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                         {"scope": f"gateway-sessions:{gateway.tenant_id}:{gateway.id}"})
        before = await db.scalar(text(f"SELECT revision FROM gateway_router_documents WHERE {SELECTED} AND {ALIVE}"), params)
        if before != body.revision:
            raise HTTPException(409, "Router state changed, retry the command")
        if before is None and key.startswith("caller-"):
            count = await db.scalar(text(f"""SELECT count(*) FROM gateway_router_documents
                WHERE tenant_id=:tenant AND gateway_id=:gateway AND document_key LIKE 'caller-%' AND {ALIVE}"""), params)
            if count >= MAX_CALLERS:
                raise HTTPException(429, "Gateway caller-session limit reached")
        await db.execute(text("""
            INSERT INTO gateway_router_documents (tenant_id, gateway_id, document_key, revision, document, expires_at)
            VALUES (:tenant, :gateway, :key, :revision, CAST(:document AS jsonb), now() + interval '24 hours')
            ON CONFLICT (tenant_id, gateway_id, document_key) DO UPDATE SET
                revision=EXCLUDED.revision, document=EXCLUDED.document, expires_at=EXCLUDED.expires_at
        """), params)
    return {"revision": params["revision"]}


async def purge_expired_sessions(store, stop, blocked):
    while not stop.is_set():
        if not blocked():
            try:
                tenants = await asyncio.to_thread(store.known_tenant_ids)
            except Exception:
                logging.getLogger(__name__).warning("Could not enumerate tenants for Gateway session expiry")
                tenants = ()
            for tenant in tenants:
                try:
                    async with transaction(tenant) as db:
                        await db.execute(text("DELETE FROM gateway_router_documents WHERE tenant_id=:tenant AND expires_at <= now()"), {"tenant": tenant})
                except Exception:
                    logging.getLogger(__name__).warning("Could not expire Gateway sessions for tenant %s", tenant)
        try:
            await asyncio.wait_for(stop.wait(), timeout=300)
        except TimeoutError:
            continue
