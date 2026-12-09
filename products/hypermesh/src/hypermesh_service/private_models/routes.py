"""Durable owner-bound upload sessions. Sealing grants no execution authority."""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt
from controlplane_tenancy.db_session import get_db_session, get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from controlplane_tenancy.tenant_membership import (
    get_active_tenant_role_member as role_member,
)
from controlplane_tenancy.tenant_membership import (
    get_tenant_role_group_ids,
)
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.models import HypermeshModelAccountBudget, HypermeshModelOwnerClosure, HypermeshModelRevision
from hypermesh_service.identity_authority import subject_banned
from hypermesh_service.private_models.contracts import (
    RevisionCreate,
    RevisionView,
    UploadGrants,
)
from hypermesh_service.private_models.storage import (
    UploadPolicy,
    blob_path,
    quarantine_storage,
    upload_policy,
)
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/private-models", tags=["private-models"])
SESSION_LIFETIME = timedelta(hours=24)
GRANT_LIFETIME = timedelta(minutes=15)


async def get_active_tenant_role_member(session, tenant_id, *, keycloak_sub, role):
    member = await role_member(session, tenant_id, keycloak_sub=keycloak_sub, role=role)
    if member is None:
        return None
    groups = await get_tenant_role_group_ids(
        session, tenant_id, user_id=member.id, role=role
    )
    banned = await subject_banned(session, tenant_id, users=(member.id,), groups=groups)
    return None if banned else member


def principal(request: Request) -> tuple[uuid.UUID, str]:
    claims = try_decode_tenant_session_jwt(bearer_secret(request))
    if (
        not claims
        or not isinstance(claims.get("sub"), str)
        or not claims["sub"].strip()
    ):
        raise HTTPException(401, "Sign in and select a tenant to manage private models")
    if (
        claims.get("azp") != "controlplane-frontend"
        or claims.get("hypermesh_smoke") is True
        or len(claims["sub"]) > 512
    ):
        raise HTTPException(403, "This session cannot manage private models")
    tenant_id = require_tenant_id(request)
    if str(tenant_id) != str(claims.get("tenant_id")):
        raise HTTPException(403, "Session tenant mismatch")
    return tenant_id, claims["sub"]


@asynccontextmanager
async def transaction(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    tenant_id, subject = await asyncio.to_thread(principal, request)
    try:
        scoped = get_db_session()
    except RuntimeError:
        scoped = None
    if scoped is not None:
        try:
            async with upload_unit(scoped, tenant_id, subject):
                yield scoped, tenant_id, subject
        finally:
            await set_current_tenant_id_guc(scoped, tenant_id)
    else:
        async with (
            get_session_maker()() as session,
            upload_unit(session, tenant_id, subject),
        ):
            yield session, tenant_id, subject


@asynccontextmanager
async def upload_unit(session, tenant_id, subject):
    try:
        await set_current_tenant_id_guc(session, tenant_id)
        member = await get_active_tenant_role_member(
            session, tenant_id, keycloak_sub=subject, role="renter"
        )
        if member is None:
            raise HTTPException(403, "An active renter membership is required")
        yield
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            503, "Model metadata could not be saved; retry this request"
        ) from None
    except BaseException:
        await session.rollback()
        raise


def view(row: HypermeshModelRevision) -> RevisionView:
    state = row.state
    if state == "uploading" and row.expires_at <= datetime.now(UTC):
        state = "expired"
    return RevisionView(
        revision_id=row.id,
        name=row.name,
        license=row.license,
        files=row.manifest,
        state=state,
        expires_at=row.expires_at,
        created_at=row.created_at,
        sealed_at=row.sealed_at,
        revoked_at=row.revoked_at,
        delete_requested_at=row.delete_requested_at,
        retain_until=row.retain_until,
        retention_hold=row.retention_hold,
        inactivity_anchor_at=row.inactivity_anchor_at,
        inactivity_notice_at=row.inactivity_notice_at,
        inactivity_delete_after=row.inactivity_delete_after,
        scan_status=row.scan_state or "pending",
        inspection=row.inspection,
    )


async def owned_revision(session, tenant_id, subject, revision_id, *, lock=True):
    query = select(HypermeshModelRevision).where(
        HypermeshModelRevision.id == revision_id,
        HypermeshModelRevision.tenant_id == tenant_id,
        HypermeshModelRevision.owner_sub == subject,
    )
    if lock:
        query = query.with_for_update()
    row = await session.scalar(query)
    if row is None:
        raise HTTPException(404, "Private model revision not found")
    return row


def require_uploading(row):
    if getattr(row, "scan_state", None) == "limited":
        raise HTTPException(409, "Scan evidence limit reached; create a new revision")
    if row.state != "uploading" or row.expires_at <= datetime.now(UTC):
        raise HTTPException(409, "Upload is sealed, aborted or expired")


def require_storage_binding(row, policy: UploadPolicy):
    if (
        row.storage_account != policy.account
        or row.storage_container != policy.container
    ):
        raise HTTPException(
            503, "Revision storage configuration changed; contact support"
        )


@router.post("", response_model=RevisionView)
async def create_revision(request: Request, response: Response, body: RevisionCreate):
    size = sum(file.size_bytes for file in body.files)
    async with transaction(request, response) as (session, tenant_id, subject):
        # Serialize quota reservation across owners and retries within a tenant.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"private-model-upload:{tenant_id}"},
        )
        if await session.get(HypermeshModelOwnerClosure, (tenant_id, subject)) is not None:
            raise HTTPException(409, "Closed model owner cannot create uploads")
        manifest = [file.model_dump() for file in body.files]
        existing = await session.scalar(
            select(HypermeshModelRevision).where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.owner_sub == subject,
                HypermeshModelRevision.request_id == body.request_id,
            )
        )
        if existing is not None:
            if (
                existing.name != body.name
                or existing.license != body.license
                or existing.manifest != manifest
            ):
                raise HTTPException(
                    409, "Request ID already belongs to a different revision"
                )
            return view(existing)
        policy = upload_policy()
        if size > policy.revision_limit:
            raise HTTPException(413, "Revision exceeds the upload size limit")
        retained = await session.scalar(
            select(func.count())
            .select_from(HypermeshModelRevision)
            .where(HypermeshModelRevision.tenant_id == tenant_id)
        )
        owner_retained = await session.scalar(
            select(func.count())
            .select_from(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.owner_sub == subject,
            )
        )
        if (
            retained >= policy.tenant_revision_limit
            or owner_retained >= policy.owner_revision_limit
        ):
            raise HTTPException(
                409, "Retained model revision limit reached; contact support"
            )
        try:
            version_budget = int(
                os.environ.get("HYPERMESH_MODEL_VERSION_BUDGET", "10000")
            )
            owner_entries = int(
                os.environ.get(
                    "HYPERMESH_MODEL_OWNER_ENTRY_LIMIT",
                    str(min(1000, version_budget // 4)),
                )
            )
            if (
                not 100 <= version_budget <= 100_000
                or not 2 <= owner_entries <= version_budget // 4
            ):
                raise ValueError()
        except ValueError:
            raise HTTPException(
                503, "Model entry budget configuration unavailable"
            ) from None
        entries = await session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        func.jsonb_array_length(HypermeshModelRevision.manifest) * 2
                    ),
                    0,
                )
            ).where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.owner_sub == subject,
            )
        )
        if entries + len(body.files) * 2 > owner_entries:
            raise HTTPException(
                409, "Retained model file-entry quota reached; contact support"
            )
        # A global aggregate has no tenant data and serializes all principals
        # sharing this account. Reservations survive deletion/soft retention.
        # Leave half the physical version budget available for recovery overhead.
        entry_limit = version_budget // 2
        incoming = len(body.files) * 2
        budget = insert(HypermeshModelAccountBudget).values(
            account=policy.account, reserved_entries=incoming,
        ).on_conflict_do_update(
            index_elements=[HypermeshModelAccountBudget.account],
            set_={"reserved_entries": HypermeshModelAccountBudget.reserved_entries + incoming},
            where=HypermeshModelAccountBudget.reserved_entries + incoming <= entry_limit,
        ).returning(HypermeshModelAccountBudget.account)
        if incoming > entry_limit or await session.scalar(budget) is None:
            raise HTTPException(409, "Shared model account entry quota reached; contact support")
        now = datetime.now(UTC)
        live = HypermeshModelRevision.state != "deleted"
        reserved = await session.scalar(
            select(func.coalesce(func.sum(HypermeshModelRevision.size_bytes), 0)).where(
                HypermeshModelRevision.tenant_id == tenant_id, live
            )
        )
        active = await session.scalar(
            select(func.count())
            .select_from(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.state == "uploading",
                HypermeshModelRevision.expires_at > now,
            )
        )
        owner_reserved = await session.scalar(
            select(func.coalesce(func.sum(HypermeshModelRevision.size_bytes), 0)).where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.owner_sub == subject,
                live,
            )
        )
        owner_active = await session.scalar(
            select(func.count())
            .select_from(HypermeshModelRevision)
            .where(
                HypermeshModelRevision.tenant_id == tenant_id,
                HypermeshModelRevision.owner_sub == subject,
                HypermeshModelRevision.state == "uploading",
                HypermeshModelRevision.expires_at > now,
            )
        )
        if (
            owner_reserved + size > policy.owner_quota
            or owner_active >= policy.owner_active_limit
        ):
            raise HTTPException(409, "Renter model upload quota reached")
        if reserved + size > policy.tenant_quota or active >= policy.active_limit:
            raise HTTPException(409, "Tenant model upload quota reached")
        row = HypermeshModelRevision(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            owner_sub=subject,
            request_id=body.request_id,
            name=body.name,
            license=body.license,
            size_bytes=size,
            state="uploading",
            manifest=manifest,
            storage_account=policy.account,
            storage_container=policy.container,
            expires_at=now + SESSION_LIFETIME,
            created_at=now,
        )
        session.add(row)
        await session.flush()
        return view(row)


@router.get("", response_model=list[RevisionView])
async def list_revisions(
    request: Request, response: Response, before: datetime | None = None
):
    async with transaction(request, response) as (session, tenant_id, subject):
        query = select(HypermeshModelRevision).where(
            HypermeshModelRevision.tenant_id == tenant_id,
            HypermeshModelRevision.owner_sub == subject,
        )
        if before:
            if before.tzinfo is None:
                raise HTTPException(422, "Pagination timestamp must include a timezone")
            query = query.where(HypermeshModelRevision.created_at < before)
        rows = await session.scalars(
            query.order_by(HypermeshModelRevision.created_at.desc()).limit(100)
        )
        return [view(row) for row in rows]


@router.get("/{revision_id}", response_model=RevisionView)
async def get_revision(request: Request, response: Response, revision_id: uuid.UUID):
    async with transaction(request, response) as (session, tenant_id, subject):
        return view(await owned_revision(session, tenant_id, subject, revision_id))


@router.post("/{revision_id}/upload-grants", response_model=UploadGrants)
async def upload_grants(request: Request, response: Response, revision_id: uuid.UUID):
    policy = upload_policy()
    async with transaction(request, response) as (session, tenant_id, subject):
        row = await owned_revision(session, tenant_id, subject, revision_id)
        require_uploading(row)
        require_storage_binding(row, policy)
        from hypermesh_service.private_models.operations import require_storage_health

        await require_storage_health(session, tenant_id, policy.account, entries=len(row.manifest))
        expires = min(row.expires_at, datetime.now(UTC) + GRANT_LIFETIME)
        from hypermesh_service.private_models.upload_broker import grants

        return UploadGrants(
            revision_id=row.id, expires_at=expires, files=grants(row, expires)
        )


@router.post("/{revision_id}/complete", response_model=RevisionView)
async def complete_revision(
    request: Request, response: Response, revision_id: uuid.UUID
):
    async with transaction(request, response) as (session, tenant_id, subject):
        row = await owned_revision(session, tenant_id, subject, revision_id)
        if row.state == "sealed":
            return view(row)
        policy = upload_policy()
        require_uploading(row)
        require_storage_binding(row, policy)
        sealed = []
        async with quarantine_storage(policy) as storage:
            semaphore = asyncio.Semaphore(8)

            async def properties(index):
                async with semaphore:
                    return await storage.properties(blob_path(tenant_id, row.id, index))

            try:
                async with asyncio.timeout(30):
                    observed = await asyncio.gather(
                        *(properties(index) for index in range(len(row.manifest))),
                        return_exceptions=True,
                    )
            except TimeoutError:
                raise HTTPException(
                    503, "Storage completion timed out; retry this request"
                ) from None
            for file, props in zip(row.manifest, observed, strict=True):
                if isinstance(props, BaseException):
                    raise props
                if props["size_bytes"] != file["size_bytes"]:
                    raise HTTPException(
                        409, "Committed file size does not match the manifest"
                    )
                sealed.append(
                    {**props, "name": file["name"], "expected_sha256": file["sha256"]}
                )
        if sum(file["size_bytes"] for file in sealed) > policy.revision_limit:
            raise HTTPException(413, "Committed revision exceeds the upload size limit")
        row.sealed_files = sealed
        row.state = "sealed"
        row.sealed_at = datetime.now(UTC)
        from hypermesh_service.private_models.scan_contracts import scan_state

        row.scan_state = scan_state(row)
        await session.flush()
        return view(row)


@router.post("/{revision_id}/abort", response_model=RevisionView)
async def abort_revision(request: Request, response: Response, revision_id: uuid.UUID):
    async with transaction(request, response) as (session, tenant_id, subject):
        row = await owned_revision(session, tenant_id, subject, revision_id)
        if row.state not in ("uploading", "aborted") or row.sealed_files:
            raise HTTPException(409, "Only an unsealed upload can be aborted")
        row.state = "aborted"
        await session.flush()
        return view(row)
