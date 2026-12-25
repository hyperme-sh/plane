"""Purpose-authenticated scanner ingress and disposable inspection work claims."""

import os
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

from controlplane_tenancy.db_session import get_db_session, get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.models import HypermeshModelRevision
from hypermesh_service.private_models.scan_contracts import (
    InspectionResult,
    ScanEvent,
    scan_state,
)
from hypermesh_service.private_models.storage import blob_path

router = APIRouter(
    prefix="/hypermesh/internal/private-models", tags=["model-inspection"]
)
CLAIM_LIFETIME = timedelta(minutes=90)
MAX_SCAN_EVIDENCE = 512


def require_worker(request: Request, *, purpose: str):
    expected = os.environ.get(f"HYPERMESH_MODEL_{purpose.upper()}_TOKEN", "")
    guard_credential(expected, f"HYPERMESH_MODEL_{purpose.upper()}_TOKEN")
    presented = request.headers.get(f"X-Model-{purpose}-Token", "")
    other = os.environ.get(
        "HYPERMESH_MODEL_INSPECTION_TOKEN"
        if purpose == "scan"
        else "HYPERMESH_MODEL_SCAN_TOKEN",
        "",
    )
    if (
        len(expected) < 32
        or secrets.compare_digest(expected.encode(), other.encode())
        or not secrets.compare_digest(expected.encode(), presented.encode())
    ):
        raise HTTPException(401, "Purpose-bound model worker credential required")


@asynccontextmanager
async def transaction(tenant_id):
    try:
        scoped = get_db_session()
    except RuntimeError:
        scoped = None
    if scoped is not None:
        try:
            async with scan_unit(scoped, tenant_id):
                yield scoped
        finally:
            await set_current_tenant_id_guc(scoped, tenant_id)
    else:
        async with get_session_maker()() as session, scan_unit(session, tenant_id):
            yield session


@asynccontextmanager
async def scan_unit(session, tenant_id):
    try:
        await set_current_tenant_id_guc(session, tenant_id)
        yield
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(503, "Model inspection state could not be saved") from None
    except BaseException:
        await session.rollback()
        raise


def source_identity(event: ScanEvent):
    expected_topic = os.environ.get("HYPERMESH_MODEL_SCAN_TOPIC_ID", "")
    if not expected_topic or event.topic.casefold() != expected_topic.casefold():
        raise HTTPException(403, "Unexpected scan topic")
    try:
        uri = urlsplit(event.data.blobUri)
        port = uri.port
    except ValueError:
        raise HTTPException(422, "Unexpected scanned blob identity") from None
    parts = uri.path.split("/")
    if (
        uri.scheme != "https"
        or uri.query
        or uri.fragment
        or uri.username
        or port
        or len(parts) != 6
    ):
        raise HTTPException(422, "Unexpected scanned blob identity")
    try:
        tenant, revision = uuid.UUID(parts[3]), uuid.UUID(parts[4])
        index = int(parts[5])
    except ValueError:
        raise HTTPException(422, "Unexpected scanned blob identity") from None
    if parts[2] != "uploads" or not 0 <= index < 64 or parts[5] != f"{index:04d}":
        raise HTTPException(422, "Unexpected scanned blob identity")
    return tenant, revision, index, uri


@router.post("/scan-results")
async def record_scan(request: Request, response: Response, body: ScanEvent):
    response.headers["Cache-Control"] = "no-store"
    require_worker(request, purpose="scan")
    tenant, revision, index, uri = source_identity(body)
    async with transaction(tenant) as session:
        row = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.id == revision,
                HypermeshModelRevision.tenant_id == tenant,
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(404, "Revision not found")
        path = blob_path(tenant, revision, index)
        if (
            uri.netloc != f"{row.storage_account}.blob.core.windows.net"
            or uri.path != f"/{row.storage_container}/{path}"
            or index >= len(row.manifest)
        ):
            raise HTTPException(403, "Scanned blob does not belong to this revision")
        if row.state == "aborted":
            return {"accepted": False, "reason": "aborted"}
        if row.state == "sealed" and not any(
            file["blob_path"] == path
            and file["etag"].strip('"') == body.data.eTag.strip('"')
            for file in row.sealed_files
        ):
            return {"accepted": False, "reason": "superseded_version"}
        evidence = list(row.scan_evidence or [])
        if any(event["event_id"] == str(body.id) for event in evidence):
            return {"accepted": True, "duplicate": True}
        if row.scan_state == "limited" or len(evidence) >= MAX_SCAN_EVIDENCE:
            # Persist a sticky closed gate even if the overflowing event is malware.
            # Acknowledge terminal rejection so it cannot poison the shared queue.
            row.scan_state = "limited"
            row.inspection_claim_id = None
            row.inspection_claim_until = None
            row.inspection = None
            return {
                "accepted": False,
                "scan_status": "limited",
                "reason": "scan_evidence_limit",
            }
        sha = (
            body.data.scanResultDetails.sha256 if body.data.scanResultDetails else None
        )
        evidence.append(
            {
                "event_id": str(body.id),
                "correlation_id": str(body.data.correlationId),
                "blob_path": path,
                "etag": body.data.eTag.strip('"'),
                "result": body.data.scanResultType,
                "sha256": sha.lower() if sha else None,
                "finished_at": body.data.scanFinishedTimeUtc.isoformat(),
            }
        )
        row.scan_evidence = evidence
        row.scan_state = scan_state(row)
        if row.scan_state != "clean":
            # A late malicious result also invalidates a prior inspection claim/result.
            row.inspection_claim_id = None
            row.inspection_claim_until = None
            row.inspection = None
        return {"accepted": True, "scan_status": row.scan_state}


class ClaimCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    claim_id: uuid.UUID


def job(row):
    return {
        "revision_id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "claim_id": str(row.inspection_claim_id),
        "claim_until": row.inspection_claim_until.isoformat(),
        "storage_account": row.storage_account,
        "storage_container": row.storage_container,
        "files": row.sealed_files,
    }


@router.post("/inspection-jobs/claim")
async def claim_inspection(request: Request, response: Response, body: ClaimCreate):
    response.headers["Cache-Control"] = "no-store"
    require_worker(request, purpose="inspection")
    now = datetime.now(UTC)
    async with transaction(body.tenant_id) as session:
        existing = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == body.tenant_id,
                HypermeshModelRevision.inspection_claim_id == body.claim_id,
                HypermeshModelRevision.inspection.is_(None),
                HypermeshModelRevision.inspection_claim_until > now,
                HypermeshModelRevision.scan_state == "clean",
            )
            .with_for_update()
        )
        if existing is not None:
            return job(existing)
        row = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == body.tenant_id,
                HypermeshModelRevision.state == "sealed",
                HypermeshModelRevision.scan_state == "clean",
                HypermeshModelRevision.inspection.is_(None),
                or_(
                    HypermeshModelRevision.inspection_claim_until.is_(None),
                    HypermeshModelRevision.inspection_claim_until <= now,
                ),
            )
            .order_by(HypermeshModelRevision.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if row is None:
            return None
        if scan_state(row) != "clean":
            raise HTTPException(409, "Scan evidence changed")
        row.inspection_claim_id = body.claim_id
        row.inspection_claim_until = now + CLAIM_LIFETIME
        return job(row)


@router.post("/{revision_id}/inspection-result")
async def record_inspection(
    request: Request,
    response: Response,
    revision_id: uuid.UUID,
    tenant_id: uuid.UUID,
    body: InspectionResult,
):
    response.headers["Cache-Control"] = "no-store"
    require_worker(request, purpose="inspection")
    async with transaction(tenant_id) as session:
        row = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.id == revision_id,
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(404, "Revision not found")
        if (
            row.inspection_claim_id != body.claim_id
            or row.scan_state != "clean"
            or scan_state(row) != "clean"
        ):
            raise HTTPException(409, "Inspection claim is no longer authorized")
        result = body.model_dump(mode="json")
        if row.inspection is not None:
            if row.inspection != result:
                raise HTTPException(409, "Inspection result already recorded")
            return {"accepted": True}
        if row.inspection_claim_until <= datetime.now(UTC):
            raise HTTPException(409, "Inspection claim expired")
        if body.status == "detected":
            expected = {file["name"]: file for file in row.sealed_files}
            if len(body.files) != len(expected) or len(
                {file.name for file in body.files}
            ) != len(expected):
                raise HTTPException(
                    409, "Inspection must cover the complete sealed manifest"
                )
            for file in body.files:
                source = expected.get(file.name)
                if source is None or (
                    file.sha256,
                    file.size_bytes,
                    file.version_id,
                    file.etag.strip('"'),
                ) != (
                    source["expected_sha256"],
                    source["size_bytes"],
                    source["version_id"],
                    source["etag"].strip('"'),
                ):
                    raise HTTPException(
                        409,
                        "Measured bytes do not match the sealed manifest and clean scan",
                    )
            if (
                body.format != "gguf"
                or not body.architecture
                or not body.interfaces
                or body.context_length is None
            ):
                raise HTTPException(
                    422, "Detected result requires a complete interface report"
                )
        row.inspection = result
        return {"accepted": True}


class InspectionFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_id: uuid.UUID
    attempt_id: uuid.UUID
    reason: Literal["storage_unavailable", "storage_binding", "inspection_timeout"]


@router.post("/{revision_id}/inspection-failure")
async def record_failure(
    request: Request,
    response: Response,
    revision_id: uuid.UUID,
    tenant_id: uuid.UUID,
    body: InspectionFailure,
):
    response.headers["Cache-Control"] = "no-store"
    require_worker(request, purpose="inspection")
    async with transaction(tenant_id) as session:
        row = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.id == revision_id,
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(404, "Revision not found")
        if row.inspection_claim_id != body.claim_id or scan_state(row) != "clean":
            raise HTTPException(409, "Inspection claim is no longer authorized")
        failures = list(row.inspection_failures or [])
        if any(item["attempt_id"] == str(body.attempt_id) for item in failures):
            return {"status": "failed" if row.inspection is not None else "retry"}
        if row.inspection is not None or row.inspection_claim_until <= datetime.now(
            UTC
        ):
            raise HTTPException(409, "Inspection claim is completed or expired")
        failures.append(
            {
                "attempt_id": str(body.attempt_id),
                "reason": body.reason,
                "at": datetime.now(UTC).isoformat(),
            }
        )
        row.inspection_failures = failures
        if len(failures) >= 3:
            row.inspection = InspectionResult(
                claim_id=body.claim_id, status="failed", reason="inspection_retry_limit"
            ).model_dump(mode="json")
            return {"status": "failed"}
        return {"status": "retry"}
