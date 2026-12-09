"""Tenant-owned review of hardware shapes reported by enrolled hosts."""

import json
import os

from fastapi import APIRouter, HTTPException, Path, Request, Response
from sqlalchemy import text

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.certification_shape import CertificationShape
from hypermesh_service.lab_qualification import operator

router = APIRouter(prefix="/hypermesh/host-qualification", tags=["certification-shapes"])


def declared_test_shape(tenant, signature: str) -> bool:
    if os.environ.get("HYPERMESH_DEPLOYMENT_TIER") != "test":
        return False
    raw = os.environ.get("HYPERMESH_TEST_APPROVED_SHAPES", "")
    if not raw or len(raw) > 65536:
        return False
    try:
        declarations = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(declarations, dict):
        return False
    signatures = declarations.get(str(tenant))
    return isinstance(signatures, list) and signature in signatures


async def observe(tenant, shape: CertificationShape) -> str:
    signature = shape.signature
    declared = declared_test_shape(tenant, signature)
    async with cert.transaction(tenant) as session:
        await session.execute(text("""
            INSERT INTO hypermesh_certification_shapes
                (tenant_id, signature, name, hardware, approved_at, approved_by)
            VALUES (:tenant, :signature, :name, CAST(:hardware AS jsonb),
                CASE WHEN :declared THEN now() END,
                CASE WHEN :declared THEN 'plane:test-shape-policy:v1' END)
            ON CONFLICT (tenant_id, signature) DO UPDATE
            SET approved_at = EXCLUDED.approved_at, approved_by = EXCLUDED.approved_by
            WHERE :declared AND hypermesh_certification_shapes.approved_at IS NULL
        """), {"tenant": tenant, "signature": signature, "name": shape.name, "hardware": shape.model_dump_json(), "declared": declared})
    return signature


async def approved_in_session(session, tenant, signature: str) -> bool:
    return bool(await session.scalar(text("""
        SELECT approved_at IS NOT NULL
        FROM hypermesh_certification_shapes
        WHERE tenant_id = :tenant AND signature = :signature
    """), {"tenant": tenant, "signature": signature}))


async def approved(tenant, signature: str) -> bool:
    async with cert.transaction(tenant) as session:
        return await approved_in_session(session, tenant, signature)


@router.get("/shapes")
async def list_shapes(request: Request, response: Response):
    cert.headers(response)
    tenant, _ = operator(request)
    async with cert.transaction(tenant) as session:
        rows = await session.execute(text("""
            SELECT signature, name, hardware, first_seen_at, approved_at, approved_by
            FROM hypermesh_certification_shapes
            WHERE tenant_id = :tenant
            ORDER BY first_seen_at DESC, signature
            LIMIT 100
        """), {"tenant": tenant})
        return {"shapes": [dict(row) for row in rows.mappings()]}


@router.put("/shapes/{signature}/approval")
async def approve_shape(request: Request, response: Response,
                        signature: str = Path(pattern=r"^sha256:[a-f0-9]{64}$")):
    cert.headers(response)
    tenant, subject = operator(request)
    async with cert.transaction(tenant) as session:
        result = await session.execute(text("""
            UPDATE hypermesh_certification_shapes
            SET approved_at = coalesce(approved_at, now()), approved_by = coalesce(approved_by, :subject)
            WHERE tenant_id = :tenant AND signature = :signature
            RETURNING signature, name, approved_at, approved_by
        """), {"tenant": tenant, "signature": signature, "subject": subject})
        row = result.mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Certification shape not found")
        return dict(row)
