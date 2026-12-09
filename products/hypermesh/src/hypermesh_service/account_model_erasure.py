"""Erase private model metadata only after owner-recorded exact blob cleanup."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import String, cast, delete, select, text

from hypermesh_service.account_lifecycle import Owner, authority
from hypermesh_service.models import (
    HypermeshJob,
    HypermeshLease,
    HypermeshModelOwnerClosure,
    HypermeshModelOwnerErasure,
    HypermeshModelRevision,
    HypermeshModelValidation,
)
from hypermesh_service.private_models.database import transaction

router = APIRouter(prefix="/hypermesh/internal/account-lifecycle")
LIMIT = 1000
CLEANUP_ACK = {
    "actor": "operations",
    "action": "deleted",
    "reason": "Exact version inventory has no live blobs",
}


def cleanup_acknowledged(row, now):
    if (
        row.state != "deleted"
        or row.retention_hold
        or (row.retain_until is not None and row.retain_until > now)
    ):
        return False
    for entry in row.lifecycle_audit or []:
        if not isinstance(entry, dict) or not all(
            entry.get(key) == value for key, value in CLEANUP_ACK.items()
        ):
            continue
        try:
            at = datetime.fromisoformat(entry["at"])
            if at.tzinfo is not None and row.created_at <= at <= now:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


@router.post("/purge-models")
async def purge_models(
    request: Request, response: Response, body: Owner, after: uuid.UUID | None = None
):
    tid, proof = await authority(request, response, body)
    if not proof["erasure_allowed"]:
        raise HTTPException(409, "Completed closure and retention boundary required")
    now = datetime.now(UTC)
    async with transaction(tid) as session:
        await session.execute(text("SET LOCAL lock_timeout='2000ms'"))
        await session.execute(text("SET LOCAL statement_timeout='10000ms'"))
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"private-model-upload:{tid}"},
        )
        marker = await session.get(
            HypermeshModelOwnerClosure, (tid, body.subject), with_for_update=True
        )
        rows = list(
            await session.scalars(
                select(HypermeshModelRevision)
                .where(
                    HypermeshModelRevision.tenant_id == tid,
                    HypermeshModelRevision.owner_sub == body.subject,
                )
                .where(HypermeshModelRevision.id > after if after is not None else True)
                .order_by(HypermeshModelRevision.id)
                .limit(LIMIT + 1)
                .with_for_update()
            )
        )
        receipt = await session.get(
            HypermeshModelOwnerErasure, (tid, body.subject), with_for_update=True
        )
        if receipt is not None and receipt.closed_at != body.closed_at:
            raise HTTPException(
                409, "Original model erasure closure cannot be replaced"
            )
        if rows and receipt is not None and receipt.completed_at is not None:
            raise HTTPException(409, "Completed model erasure has unexpected new rows")
        if rows and (
            marker is None
            or marker.closed_at > body.closed_at
            or (marker.closed_at > now - timedelta(days=89) and not await session.scalar(
                text("SELECT public.hypermesh_personal_model_wait(:subject,:tenant,:closed)"),
                {"subject": body.subject, "tenant": tid, "closed": marker.closed_at},
            ))
        ):
            raise HTTPException(
                409, "Original model closure and retention boundary required"
            )
        if receipt is None and not rows and marker is None:
            # Complete native discovery found no model owner; do not create an
            # erasure record in an unrelated tenant. Coordinator must still
            # compare these zero counts to its frozen original inventory.
            return {
                "complete": True,
                "blocked_in_batch": 0,
                "more": False,
                "next_after": None,
                "revisions": 0,
                "validations": 0,
                "lease_targets": 0,
                "completed_at": now.isoformat(),
            }
        if receipt is None:
            receipt = HypermeshModelOwnerErasure(
                tenant_id=tid,
                owner_sub=body.subject,
                closed_at=body.closed_at,
                revisions=0,
                validations=0,
                lease_targets=0,
            )
            session.add(receipt)
        blocked = 0
        for row in rows[:LIMIT]:
            if not cleanup_acknowledged(row, now):
                blocked += 1
                continue
            validations = list(
                await session.scalars(
                    select(HypermeshModelValidation)
                    .where(
                        HypermeshModelValidation.tenant_id == tid,
                        HypermeshModelValidation.revision_id == row.id,
                    )
                    .limit(100_001)
                    .with_for_update()
                )
            )
            identifiers = select(cast(HypermeshModelValidation.id, String)).where(
                HypermeshModelValidation.tenant_id == tid,
                HypermeshModelValidation.revision_id == row.id,
            )
            leases = list(
                await session.scalars(
                    select(HypermeshLease)
                    .where(
                        HypermeshLease.tenant_id == tid,
                        HypermeshLease.private_model["validation_id"].astext.in_(
                            identifiers
                        ),
                    )
                    .order_by(HypermeshLease.id)
                    .limit(100_001)
                    .with_for_update()
                )
            )
            jobs = list(
                await session.scalars(
                    select(HypermeshJob)
                    .where(
                        HypermeshJob.tenant_id == tid,
                        HypermeshJob.source_ref == f"hmblob:{row.id}",
                    )
                    .limit(100_001)
                    .with_for_update()
                )
            )
            if max(len(validations), len(leases), len(jobs)) > 100_000:
                raise HTTPException(503, "Model erasure child inventory exceeds limit")
            if (
                any(
                    lease.status not in {"offered", "ended", "failed", "refunded"}
                    for lease in leases
                )
                or any(job.status not in {"passed", "failed"} for job in jobs)
                or any(value.owner_sub != body.subject for value in validations)
            ):
                blocked += 1
                continue
            for lease in leases:
                if "target" in lease.private_model:
                    # The SQL guard permits precisely this destructive change,
                    # after the same physical/retention evidence, under row locks.
                    lease.private_model = {
                        key: value
                        for key, value in lease.private_model.items()
                        if key != "target"
                    }
                    receipt.lease_targets += 1
            await session.flush()
            for job in jobs:
                job.ticket = job.dispatch_skip_reason = None
            if validations:
                await session.execute(
                    delete(HypermeshModelValidation).where(
                        HypermeshModelValidation.tenant_id == tid,
                        HypermeshModelValidation.revision_id == row.id,
                    )
                )
            await session.delete(row)
            receipt.revisions += 1
            receipt.validations += len(validations)
        await session.flush()
        remaining = await session.scalar(
            select(HypermeshModelRevision.id)
            .where(
                HypermeshModelRevision.tenant_id == tid,
                HypermeshModelRevision.owner_sub == body.subject,
            )
            .limit(1)
        )
        complete = remaining is None
        if complete:
            receipt.completed_at = receipt.completed_at or now
            if marker is not None:
                marker.reason = "Verified account closure"
        return {
            "complete": complete,
            "blocked_in_batch": blocked,
            "more": len(rows) > LIMIT,
            "next_after": str(rows[LIMIT - 1].id) if len(rows) > LIMIT else None,
            "revisions": receipt.revisions,
            "validations": receipt.validations,
            "lease_targets": receipt.lease_targets,
            "completed_at": receipt.completed_at.isoformat()
            if receipt.completed_at
            else None,
        }
