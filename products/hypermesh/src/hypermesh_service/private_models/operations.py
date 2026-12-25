"""Durable closure precedes stop/eviction and eventual manifest-aware deletion."""

import asyncio
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import String, cast, func, select, text, update

from hypermesh_service.models import (
    HypermeshJob,
    HypermeshLease,
    HypermeshModelAccountBudget,
    HypermeshModelRevision,
    HypermeshModelOwnerClosure,
    HypermeshModelStorageHealth,
    HypermeshModelValidation,
    HypermeshRevokedTicket,
    HypermeshTicket,
)
from hypermesh_service.private_models.database import transaction
from hypermesh_service.private_models.routes import (
    get_active_tenant_role_member,
    owned_revision,
    principal,
    view,
)

router = APIRouter(prefix="/hypermesh/private-models", tags=["private-model-lifecycle"])
internal = APIRouter(
    prefix="/hypermesh/internal/private-models", tags=["private-model-operations"]
)


def require_operations(request):
    expected = os.environ.get("HYPERMESH_MODEL_OPERATIONS_TOKEN", "")
    guard_credential(expected, "HYPERMESH_MODEL_OPERATIONS_TOKEN")
    other = [
        os.environ.get(f"HYPERMESH_MODEL_{purpose}_TOKEN", "")
        for purpose in ("SCAN", "INSPECTION")
    ]
    if (
        len(expected) < 32
        or expected in other
        or not secrets.compare_digest(
            expected.encode(),
            request.headers.get("X-Model-Operations-Token", "").encode(),
        )
    ):
        raise HTTPException(401, "Purpose-bound model operations credential required")


def retention_days(*, fail_safe=False):
    try:
        days = int(os.environ.get("HYPERMESH_MODEL_RETENTION_DAYS", "30"))
        if not 1 <= days <= 365:
            raise ValueError()
        return days
    except ValueError:
        if fail_safe:
            # Closing access never depends on this setting: keep the data for the
            # longest valid period instead of refusing to revoke.
            return 365
        raise HTTPException(503, "Model retention configuration unavailable") from None


async def require_storage_health(session, tenant, account, *, entries=1):
    health = await session.get(HypermeshModelStorageHealth, (tenant, account))
    now = datetime.now(UTC)
    try:
        budget = int(
            os.environ.get("HYPERMESH_MODEL_PHYSICAL_BUDGET_BYTES", "1000000000000")
        )
        versions = int(os.environ.get("HYPERMESH_MODEL_VERSION_BUDGET", "10000"))
        if budget < 50_000_000_000 or not 100 <= versions <= 100_000:
            raise ValueError()
    except ValueError:
        raise HTTPException(
            503, "Model storage budget configuration unavailable"
        ) from None
    if (
        health is None
        or not health.healthy
        or health.observed_at < now - timedelta(minutes=5)
        or health.observed_at > now
        or health.janitor_at < now - timedelta(hours=1)
        or health.janitor_at > now
        or health.queue_age_seconds > 300
    ):
        raise HTTPException(503, "Model storage monitoring or cleanup is unavailable")
    # A whole-revision margin stops new grants before the physical budget. SAS
    # itself cannot encode a byte cap; issued grants expire within 15 minutes.
    if (
        health.physical_bytes + 50_000_000_000 > budget
        # Each manifest entry can add a data version and a mutex version.
        or health.version_count + 2 * entries > versions
    ):
        raise HTTPException(409, "Model physical storage budget reached")


ESSENTIAL_AUDIT_ACTIONS = ("revoke", "delete_requested", "deleted")


def audit(row, actor, action, reason):
    history = list(row.lifecycle_audit or [])
    if len(history) >= 256:
        if action not in ESSENTIAL_AUDIT_ACTIONS:
            raise HTTPException(409, "Model lifecycle audit limit reached")
        # Closing access must never be blocked by a full history: make room
        # by dropping the oldest ordinary entries, keeping closure records.
        while len(history) >= 256:
            ordinary = next(
                (i for i, entry in enumerate(history) if entry.get("action") not in ESSENTIAL_AUDIT_ACTIONS),
                None,
            )
            if ordinary is None:
                break
            del history[ordinary]
    row.lifecycle_audit = [
        *history,
        {
            "actor": actor,
            "action": action,
            "reason": reason,
            "at": datetime.now(UTC).isoformat(),
        },
    ]


async def enqueue(session, tenant, device, kind, *, lease=None, scope=None, revision=None):
    job_id = uuid.uuid5(
        uuid.NAMESPACE_URL, f"hm-private:{tenant}:{kind}:{lease or scope.id}:{device}"
    )
    existing = await session.get(HypermeshJob, job_id)
    if existing is not None:
        if existing.status == "failed":
            existing.status, existing.reason = "pending", None
        return
    target = scope.target if scope else {}
    session.add(
        HypermeshJob(
            id=job_id,
            tenant_id=tenant,
            device_id=device,
            kind=kind,
            lease_id=lease,
            status="pending",
            created_at=datetime.now(UTC),
            catalog_id=f"private-{scope.id.hex}" if scope else None,
            # Lifecycle stops carry the revision so their result goes through the
            # same pending-to-terminal claim as other private jobs.
            source_ref=f"hmblob:{scope.revision_id}" if scope else (f"hmblob:{revision}" if revision else None),
            file_hash=f"sha256:{target['file_sha256']}" if scope else None,
            image_ref=target.get("runtime_image"),
            runtime=target.get("runtime"),
            size_bytes=target.get("size_bytes"),
        )
    )


async def close_work(session, tenant, revision):
    scopes = list(
        await session.scalars(
            select(HypermeshModelValidation).where(
                HypermeshModelValidation.tenant_id == tenant,
                HypermeshModelValidation.revision_id == revision.id,
            )
        )
    )
    for scope in scopes:
        scope.state = "revoked"
        await enqueue(session, tenant, scope.lab_device_id, "model_evict", scope=scope)
        leases = list(
            await session.scalars(
                select(HypermeshLease).where(
                    HypermeshLease.tenant_id == tenant,
                    HypermeshLease.private_model["validation_id"].astext
                    == str(scope.id),
                )
                # Lock before deciding what to stop and revoke so a racing
                # activation serializes behind (or ahead of) this transaction.
                .order_by(HypermeshLease.id)
                .with_for_update()
            )
        )
        for lease in leases:
            if lease.device_id is not None:
                if lease.status in ("paid", "starting", "active", "suspended"):
                    await enqueue(
                        session, tenant, lease.device_id, "lease_stop",
                        lease=lease.id, revision=revision.id,
                    )
                    if await session.get(HypermeshRevokedTicket, lease.id) is None:
                        session.add(
                            HypermeshRevokedTicket(lease_id=lease.id, tenant_id=tenant)
                        )
                    ticket = await session.get(HypermeshTicket, lease.id)
                    if ticket is not None:
                        await session.delete(ticket)
                await enqueue(
                    session,
                    tenant,
                    lease.device_id,
                    "model_evict",
                    lease=lease.id,
                    scope=scope,
                )
    pending = list(
        await session.scalars(
            select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant,
                HypermeshJob.source_ref == f"hmblob:{revision.id}",
                HypermeshJob.kind == "lease_start",
                HypermeshJob.status == "pending",
            )
        )
    )
    for job in pending:
        job.status, job.reason = "failed", "private_model_revoked"


async def close_revision(session, tenant, row, actor, reason, *, delete=False):
    now = datetime.now(UTC)
    if row.state == "deleted":
        return
    if row.revoked_at is None:
        audit(row, actor, "revoke", reason)
        row.revoked_at = now
        row.retain_until = max(
            now + timedelta(days=retention_days(fail_safe=True)), row.expires_at + timedelta(hours=1)
        )
    if delete and row.delete_requested_at is None:
        audit(row, actor, "delete_requested", reason)
        row.delete_requested_at = now
    row.state = "deleting" if row.delete_requested_at else "revoked"
    row.inspection_claim_id = row.inspection_claim_until = None
    await close_work(session, tenant, row)


class Closure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=256)


async def owner_close(request, response, revision_id, body, *, delete=False):
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant) as session:
        if (
            await get_active_tenant_role_member(
                session, tenant, keycloak_sub=subject, role="renter"
            )
            is None
        ):
            raise HTTPException(403, "Active renter membership required")
        row = await owned_revision(session, tenant, subject, revision_id)
        await close_revision(session, tenant, row, subject, body.reason, delete=delete)
        return view(row)


@router.post("/{revision_id}/revoke")
async def revoke(
    request: Request, response: Response, revision_id: uuid.UUID, body: Closure
):
    return await owner_close(request, response, revision_id, body)


@router.post("/{revision_id}/delete")
async def delete(
    request: Request, response: Response, revision_id: uuid.UUID, body: Closure
):
    return await owner_close(request, response, revision_id, body, delete=True)


HEALTH_CLOCK_SKEW = timedelta(seconds=60)


class Health(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    account: str = Field(pattern=r"^[a-z0-9]{3,24}$")
    observed_at: datetime
    janitor_at: datetime
    physical_bytes: int = Field(ge=0, le=2**63 - 1)
    version_count: int = Field(ge=0, le=2**63 - 1)
    queue_age_seconds: int = Field(ge=0, le=2**63 - 1)
    healthy: bool


@internal.post("/storage-health")
async def record_health(request: Request, body: Health):
    require_operations(request)
    now = datetime.now(UTC)
    if body.account != os.environ.get("HYPERMESH_MODEL_STORAGE_ACCOUNT") or any(
        stamp.tzinfo is None
        or stamp > now + HEALTH_CLOCK_SKEW
        or stamp < now - timedelta(minutes=5)
        for stamp in (body.observed_at, body.janitor_at)
    ):
        raise HTTPException(
            409, "Storage health account or observation binding differs"
        )
    # A worker clock slightly ahead of this node is tolerated, but a recorded
    # observation never claims to be newer than the time it was received.
    body.observed_at = min(body.observed_at, now)
    body.janitor_at = min(body.janitor_at, now)
    async with transaction(body.tenant_id) as session:
        row = await session.get(
            HypermeshModelStorageHealth,
            (body.tenant_id, body.account),
            with_for_update=True,
        )
        if row and row.observed_at >= body.observed_at:
            return {"accepted": False}
        if row is None:
            row = HypermeshModelStorageHealth(
                tenant_id=body.tenant_id, account=body.account
            )
            session.add(row)
        for key, value in body.model_dump(exclude={"tenant_id", "account"}).items():
            setattr(row, key, value)
        return {"accepted": True}


class Retention(Closure):
    hold: bool


ACCOUNT_CLOSURE_RETENTION = timedelta(days=90)


class OwnerClosure(Closure):
    owner_sub: str = Field(min_length=1, max_length=512)
    closed_at: AwareDatetime


def closure_view(row):
    return {"tenant_id": str(row.tenant_id), "owner_sub": row.owner_sub,
            "closed_at": row.closed_at, "recorded_at": row.recorded_at,
            "delete_after": row.closed_at + ACCOUNT_CLOSURE_RETENTION}


@internal.post("/owner-closure")
async def record_owner_closure(request: Request, response: Response, tenant_id: uuid.UUID, body: OwnerClosure):
    """Trusted account-owner/operator input; not an identity closure endpoint."""
    require_operations(request)
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(UTC)
    if body.closed_at > now or not body.owner_sub.strip():
        raise HTTPException(422, "An actual account closure time and owner are required")
    async with transaction(tenant_id) as session:
        # The same fence as upload creation closes the no-row insertion race.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                              {"key": f"private-model-upload:{tenant_id}"})
        row = await session.get(HypermeshModelOwnerClosure, (tenant_id, body.owner_sub), with_for_update=True)
        if row is not None:
            if row.closed_at != body.closed_at or row.reason != body.reason:
                raise HTTPException(409, "Original model-owner closure cannot be replaced")
            return closure_view(row)
        row = HypermeshModelOwnerClosure(tenant_id=tenant_id, owner_sub=body.owner_sub,
            closed_at=body.closed_at.astimezone(UTC), recorded_at=now, reason=body.reason)
        session.add(row)
        return closure_view(row)


@internal.get("/owner-closure")
async def owner_closure_status(request: Request, response: Response, tenant_id: uuid.UUID, owner_sub: str):
    require_operations(request)
    response.headers["Cache-Control"] = "no-store"
    async with transaction(tenant_id) as session:
        row = await session.get(HypermeshModelOwnerClosure, (tenant_id, owner_sub))
        if row is None:
            raise HTTPException(404, "Model-owner closure not recorded")
        return closure_view(row)


@internal.post("/offboard-tenant")
async def offboard_tenant(request: Request, tenant_id: uuid.UUID, body: Closure):
    """Operator closure of every model a tenant still holds.

    Tenant deletion is refused while any revision has bytes in storage. This path
    revokes and delete-requests them all, and makes them eligible for cleanup now
    instead of after the retention period, so the janitor can remove the bytes and
    the tenant can then be deleted. A revision under an operator retention hold is
    closed but kept until the hold is released; it is reported as held.
    """

    require_operations(request)
    async with transaction(tenant_id) as session:
        rows = list(await session.scalars(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.state != "deleted",
            )
            .order_by(HypermeshModelRevision.id)
            .with_for_update()
        ))
        now = datetime.now(UTC)
        for row in rows:
            await close_revision(session, tenant_id, row, "operations", body.reason, delete=True)
            if not row.retention_hold:
                row.retain_until = min(row.retain_until or now, now)
        return {
            "tenant_id": str(tenant_id),
            "closed": len(rows),
            "held": sum(1 for row in rows if row.retention_hold),
        }


@internal.post("/{revision_id}/retention")
async def hold(
    request: Request, revision_id: uuid.UUID, tenant_id: uuid.UUID, body: Retention
):
    require_operations(request)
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
            body.hold
            and row.cleanup_claim_until
            and row.cleanup_claim_until > datetime.now(UTC)
        ):
            raise HTTPException(
                409, "A bounded cleanup operation is in progress; retry preservation"
            )
        if row.retention_hold != body.hold:
            audit(
                row,
                "operations",
                "retention_hold" if body.hold else "retention_release",
                body.reason,
            )
            row.retention_hold = body.hold
        return view(row)


async def reconciliation_authorities(tenant_id, scopes):
    from hypermesh_service.private_models.renter import approved_authority

    semaphore = asyncio.Semaphore(32)
    async def check(scope):
        async with semaphore:
            try:
                await approved_authority(tenant_id, scope)
                return True
            except HTTPException as exc:
                if exc.status_code >= 500:
                    raise
                return False
    tasks = [asyncio.ensure_future(check(scope)) for scope in scopes]
    try:
        async with asyncio.timeout(20):
            await asyncio.gather(*tasks)
        return [task.result() for task in tasks]
    except TimeoutError:
        raise HTTPException(503, "Model authority reconciliation timed out") from None
    finally:
        # A server failure or the deadline must not leave queued or in-flight
        # authority checks running after the request has returned.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@internal.post("/reconcile")
async def reconcile(request: Request, tenant_id: uuid.UUID):
    try:
        async with asyncio.timeout(25):
            return await reconcile_bounded(request, tenant_id)
    except TimeoutError:
        raise HTTPException(503, "Model reconciliation timed out") from None



async def retain_closed_owner_revision(session, tenant, row, closure, now):
    """Do not stop a running commitment to satisfy the account retention date."""
    if row.retention_hold or now < closure.closed_at + ACCOUNT_CLOSURE_RETENTION:
        return
    from hypermesh_service.private_models.retention import commitment
    live = await commitment(session, tenant, row.id, now)
    if live is not None:
        return
    await close_revision(session, tenant, row, "operations", "account_closed_90_days", delete=True)
    # No additional 30-day owner-deletion window after the closure grace period.
    row.retain_until = max(row.delete_requested_at, row.expires_at + timedelta(hours=1))


async def reconcile_revision(session, tenant_id, row, now):
    from hypermesh_service.private_models.retention import commitment, last_use, record_clock

    if row.state in ("revoked", "deleting"):
        await close_work(session, tenant_id, row)
    closure = await session.get(HypermeshModelOwnerClosure, (tenant_id, row.owner_sub))
    if closure is not None and now >= closure.closed_at + ACCOUNT_CLOSURE_RETENTION:
        await retain_closed_owner_revision(session, tenant_id, row, closure, now)
    elif row.state not in ("uploading", "aborted", "deleted"):
        anchor = await last_use(session, tenant_id, row, now)
        deadline = record_clock(row, anchor, now)
        if now >= deadline and not row.retention_hold:
            if await commitment(session, tenant_id, row.id, now) is None:
                await close_revision(session, tenant_id, row, "operations", "inactive_365_days", delete=True)
                # The policy deadline is not followed by another ordinary grace period.
                row.retain_until = max(row.delete_requested_at, row.expires_at + timedelta(hours=1))
    if row.state == "sealed" and row.scan_state == "pending" and row.sealed_at and row.sealed_at < now - timedelta(hours=24):
        row.scan_state = "error"


async def reconcile_bounded(request, tenant_id):
    require_operations(request)
    from hypermesh_service.private_models.renter import approved

    now = datetime.now(UTC)
    cursor, checked = None, 0
    while True:
        async with transaction(tenant_id, release=True) as session:
            query = select(HypermeshModelRevision).where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.state != "deleted",
            )
            if cursor is not None:
                query = query.where(HypermeshModelRevision.id > cursor)
            rows = list(await session.scalars(
                query.order_by(HypermeshModelRevision.id).limit(128).with_for_update()
            ))
            for row in rows:
                await reconcile_revision(session, tenant_id, row, now)
            if not rows:
                break
            cursor = rows[-1].id
            checked += len(rows)
    live = select(HypermeshLease.private_model["validation_id"].astext).where(
        HypermeshLease.tenant_id == tenant_id,
        HypermeshLease.status.in_(("paid", "starting", "active", "suspended")),
    )
    cursor = None
    while True:
        # Keyset pages cover every live scope without retaining an unbounded
        # tenant history or a connection during remote authority checks.
        async with transaction(tenant_id, release=True) as session:
            query = select(HypermeshModelValidation).where(
                HypermeshModelValidation.tenant_id == tenant_id,
                HypermeshModelValidation.state == "reported",
                cast(HypermeshModelValidation.id, String).in_(live),
            )
            if cursor is not None:
                query = query.where(HypermeshModelValidation.id > cursor)
            scopes = list(await session.scalars(query.order_by(HypermeshModelValidation.id).limit(128)))
            for scope in scopes:
                session.expunge(scope)
        if not scopes:
            break
        cursor = scopes[-1].id
        decisions = await reconciliation_authorities(tenant_id, scopes)
        async with transaction(tenant_id, release=True) as session:
            for snapshot, allowed in zip(scopes, decisions, strict=True):
                scope = await session.get(HypermeshModelValidation, snapshot.id, with_for_update=True, populate_existing=True)
                if scope is None:
                    continue
                row = await session.get(HypermeshModelRevision, scope.revision_id, with_for_update=True)
                if row is None:
                    continue
                try:
                    await approved(session, tenant_id, scope, check_authority=False)
                    if scope.target != snapshot.target or scope.evidence != snapshot.evidence or not allowed:
                        raise HTTPException(409, "Model authority or scope changed")
                except HTTPException as exc:
                    if exc.status_code >= 500:
                        raise
                    await close_revision(session, tenant_id, row, "operations", "scope_no_longer_allowed")
    return {"checked": checked}


def discarded_upload(row, now):
    """A never-sealed upload may finalize only after every grant has expired."""
    return (
        row.state in ("uploading", "aborted")
        and not row.sealed_files
        and (row.retain_until is None or row.retain_until <= now)
        and row.created_at <= now - timedelta(hours=25)
        and row.expires_at + timedelta(hours=1) <= now
    )


def staged_cleanup_state(row, now):
    if row.state in ("uploading", "aborted"):
        return True
    return (row.state == "deleting" and not row.sealed_files
            and row.expires_at + timedelta(hours=1) <= now)


async def deletion_blocker(session, tenant_id, row, now):
    if row.state == "deleted":
        return "already_deleted"
    if row.retention_hold:
        return "preservation_hold"
    if (not (discarded_upload(row, now) or
                    row.delete_requested_at is not None and
                    row.retain_until is not None and row.retain_until <= now)):
        return "retention_window"
    scopes = select(cast(HypermeshModelValidation.id, String)).where(
        HypermeshModelValidation.tenant_id == tenant_id,
        HypermeshModelValidation.revision_id == row.id,
    )
    live = await session.scalar(select(HypermeshLease.id).where(
        HypermeshLease.tenant_id == tenant_id,
        HypermeshLease.private_model["validation_id"].astext.in_(scopes),
        HypermeshLease.status.in_(("paid", "starting", "active", "suspended")),
    ).limit(1))
    if live:
        return "paid_commitment"
    evict = await session.scalar(select(HypermeshJob.id).where(
        HypermeshJob.tenant_id == tenant_id,
        HypermeshJob.source_ref == f"hmblob:{row.id}",
        HypermeshJob.kind == "model_evict", HypermeshJob.status != "passed",
    ).limit(1))
    return "host_eviction" if evict is not None else None



async def cleanup_status(session, tenant_id, row, now, policy_due, blocker):
    if blocker != "retention_window" or policy_due > now:
        return blocker
    if row.delete_requested_at is None:
        from hypermesh_service.private_models.retention import commitment
        if await commitment(session, tenant_id, row.id, now, lock=False) is not None:
            return "lease_commitment"
        return "pending_reconciliation"
    if row.expires_at + timedelta(hours=1) > now:
        return "grant_expiry_margin"
    return blocker


async def deletion_eligible(session, tenant_id, row, now):
    return await deletion_blocker(session, tenant_id, row, now) is None


@internal.get("/retention-plan")
async def retention_plan(request: Request, tenant_id: uuid.UUID):
    require_operations(request)
    async with transaction(tenant_id) as session:
        rows = list(
            await session.scalars(
                select(HypermeshModelRevision)
                .where(HypermeshModelRevision.tenant_id == tenant_id)
                .order_by(HypermeshModelRevision.created_at)
                .limit(1001)
            )
        )
        if len(rows) > 1000:
            raise HTTPException(409, "Model retention inventory limit reached")
        now = datetime.now(UTC)
        protected, prefixes, deleted, decisions = [], [], [], []
        declared = {}
        for row in rows:
            prefix = f"uploads/{tenant_id}/{row.id}/"
            for index, file in enumerate(row.manifest):
                declared[f"{prefix}{index:04d}"] = file["size_bytes"]
            closure = await session.get(HypermeshModelOwnerClosure, (tenant_id, row.owner_sub))
            from hypermesh_service.private_models.retention import deadlines, last_use
            anchor = await last_use(session, tenant_id, row, now)
            inactive, policy_due = deadlines(row, anchor, closure)
            blocker = await deletion_blocker(session, tenant_id, row, now)
            decisions.append({
                "revision_id": str(row.id), "inactivity_delete_after": inactive,
                "policy_delete_after": policy_due, "cleanup_not_before": row.retain_until,
                "blocked_by": await cleanup_status(session, tenant_id, row, now, policy_due, blocker),
            })
            if (
                row.retention_hold
                or not row.sealed_files and row.retain_until is not None and row.retain_until > now
                or row.state == "uploading"
                and row.expires_at + timedelta(hours=1) > now
            ):
                prefixes.append(prefix)
                continue
            may_delete = blocker is None

            if may_delete:
                deleted.append(str(row.id))
            else:
                protected.extend(
                    {"path": file["blob_path"], "version_id": file["version_id"]}
                    for file in row.sealed_files or []
                )
        return {
            "tenant_id": str(tenant_id),
            "protected_prefixes": prefixes,
            "declared_files": declared,
            "protected_versions": protected,
            "deletion_revisions": deleted,
            "retention_decisions": decisions,
            "orphan_before": (now - timedelta(hours=25)).isoformat(),
        }


class CleanupFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    revision_id: uuid.UUID
    index: int = Field(ge=0, le=63)
    version_id: str | None = Field(default=None, min_length=1, max_length=128)
    created_at: datetime
    lock_marker: bool = False


@internal.post("/cleanup-claim")
async def cleanup_claim(request: Request, body: CleanupFile):
    require_operations(request)
    now = datetime.now(UTC)
    if body.created_at.tzinfo is None or body.created_at > now - timedelta(hours=25):
        return {"allowed": False}
    async with transaction(body.tenant_id) as session:
        row = await session.scalar(
            select(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == body.tenant_id,
                HypermeshModelRevision.id == body.revision_id,
            )
            .with_for_update()
        )
        if row is None:
            # Unknown paths need an operator investigation, not blind deletion.
            return {"allowed": False}
        if (
            row.retention_hold
            or not row.sealed_files and row.retain_until is not None and row.retain_until > now
            or row.state == "uploading"
            and row.expires_at + timedelta(hours=1) > now
        ):
            return {"allowed": False}
        if body.version_id is None and (body.lock_marker or not staged_cleanup_state(row, now)):
            return {"allowed": False}
        if body.index >= len(row.manifest):
            return {"allowed": False}
        if not row.sealed_files and row.state != "uploading" and not await deletion_eligible(session, body.tenant_id, row, now):
            return {"allowed": False}
        path = f"uploads/{body.tenant_id}/{body.revision_id}/{body.index:04d}"
        if body.lock_marker:
            path = "locks/" + path
        sealed = any(
            file["blob_path"] == path and file["version_id"] == body.version_id
            for file in row.sealed_files or []
        )
        if sealed:
            scopes = await session.scalars(
                select(HypermeshModelValidation.id).where(
                    HypermeshModelValidation.tenant_id == body.tenant_id,
                    HypermeshModelValidation.revision_id == row.id,
                )
            )
            live = await session.scalar(
                select(HypermeshLease.id)
                .where(
                    HypermeshLease.tenant_id == body.tenant_id,
                    HypermeshLease.private_model["validation_id"].astext.in_(
                        [str(value) for value in scopes]
                    ),
                    HypermeshLease.status.in_(
                        ("paid", "starting", "active", "suspended")
                    ),
                )
                .limit(1)
            )
            evict = await session.scalar(
                select(HypermeshJob.id)
                .where(
                    HypermeshJob.tenant_id == body.tenant_id,
                    HypermeshJob.source_ref == f"hmblob:{row.id}",
                    HypermeshJob.kind == "model_evict",
                    HypermeshJob.status != "passed",
                )
                .limit(1)
            )
            if not row.delete_requested_at or row.retain_until > now or live or evict:
                return {"allowed": False}
        row.cleanup_claim_until = now + timedelta(seconds=60)
        return {
            "allowed": True,
            "expires_at": row.cleanup_claim_until,
            "path": path,
            "account": row.storage_account,
            "container": row.storage_container,
        }


@internal.post("/{revision_id}/cleanup-complete")
async def cleanup_complete(
    request: Request, revision_id: uuid.UUID, tenant_id: uuid.UUID
):
    require_operations(request)
    async with transaction(tenant_id) as session:
        row = await session.scalar(select(HypermeshModelRevision).where(
            HypermeshModelRevision.tenant_id == tenant_id,
            HypermeshModelRevision.id == revision_id,
        ).with_for_update())
        if row is None:
            raise HTTPException(404, "Revision not found")
        if row.state == "deleted":
            return view(row)
        if not await deletion_eligible(session, tenant_id, row, datetime.now(UTC)):
            raise HTTPException(409, "Revision retention or runtime cleanup is incomplete")
        if row.state != "deleted":
            audit(
                row,
                "operations",
                "deleted",
                "Exact version inventory has no live blobs",
            )
            row.state = "deleted"
            # The worker completes a revision only after a full inventory shows
            # no data or mutex versions, so its shared account entries are free.
            await session.execute(
                update(HypermeshModelAccountBudget)
                .where(HypermeshModelAccountBudget.account == row.storage_account)
                .values(
                    reserved_entries=func.greatest(
                        HypermeshModelAccountBudget.reserved_entries - len(row.manifest) * 2, 0
                    )
                )
            )
        return view(row)
