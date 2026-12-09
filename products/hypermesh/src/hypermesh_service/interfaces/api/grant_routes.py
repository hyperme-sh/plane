"""fyber.privilege_grant v0 HTTP door.

Public gateway path: /api/v1/grants/v0/grants (Hypermesh / Hyperme.sh).
Contract verbs stay /v0/grants behind that product prefix. Site proposes.
Plane operator mints / revokes. Site list is status-narrowed only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request, status

from hypermesh_service.domain.models import looks_like_site_machine_token
from hypermesh_service.operator_auth import require_plane_operator, require_resolve_actor
from hypermesh_service.privilege_grant import (
    IDEMPOTENCY_HEADER,
    ListStatus,
    PrivilegeGrant,
    PrivilegeGrantCreate,
    PrivilegeGrantPublic,
    PrivilegeGrantResolve,
    PrivilegeGrantRevoke,
    apply_expire,
    apply_resolve,
    apply_revoke,
    grant_is_due,
    new_proposed_grant,
    normalize_idempotency_key,
)
from hypermesh_service.site_auth import (
    bearer_secret,
    require_site_machine_token,
    require_site_token_still_live,
    require_token_site_id,
)
from hypermesh_service.store import HypermeshStore, new_seeded_store

router = APIRouter(prefix="/grants", tags=["fyber.privilege_grant"])

_SITE_SECURITY = [{"SiteMachineToken": []}]
_PLANE_SECURITY = [{"BearerAuth": []}]
_SITE_OR_PLANE = [{"SiteMachineToken": []}, {"BearerAuth": []}]


def _store(request: Request) -> HypermeshStore:
    store = getattr(request.app.state, "hm_store", None)
    if store is None:
        store = new_seeded_store()
        request.app.state.hm_store = store
    return store


def _site_principal(request: Request):
    return require_site_machine_token(request, _store(request))


def _grant_or_404(store: HypermeshStore, tenant_id: uuid.UUID, grant_id: uuid.UUID) -> PrivilegeGrant:
    grant = store.privilege_grants_for(tenant_id).get(grant_id)
    if grant is None:
        raise HTTPException(status_code=404, detail="Grant not found")
    return grant


def _site_grant_or_404(request: Request, grant_id: uuid.UUID) -> PrivilegeGrant:
    principal = _site_principal(request)
    store = _store(request)
    grant = _grant_or_404(store, principal.tenant_id, grant_id)
    if grant.site_id != principal.site_id:
        raise HTTPException(status_code=404, detail="Grant not found")
    require_site_token_still_live(store, principal)
    return grant


def _get_grant(request: Request, grant_id: uuid.UUID) -> PrivilegeGrant:
    secret = bearer_secret(request)
    if secret is not None and looks_like_site_machine_token(secret):
        return _site_grant_or_404(request, grant_id)
    tenant_id = require_plane_operator(request)
    return _grant_or_404(_store(request), tenant_id, grant_id)


def _public(grant: PrivilegeGrant) -> PrivilegeGrantPublic:
    return grant.to_public()


def _save(store: HypermeshStore, grant: PrivilegeGrant) -> PrivilegeGrant:
    store.privilege_grants_for(grant.tenant_id)[grant.grant_id] = grant
    return grant


def _ticket_reason(store: HypermeshStore, tenant_id: uuid.UUID, ticket_id: uuid.UUID | None) -> str | None:
    if ticket_id is None:
        return None
    ticket = store.auditor_tickets_for(tenant_id).get(ticket_id)
    if ticket is None:
        return None
    return ticket.reason_code


def _refresh_grant(store: HypermeshStore, grant: PrivilegeGrant, *, now: datetime | None = None) -> PrivilegeGrant:
    clock = now or datetime.now(UTC)
    due = grant_is_due(grant, now=clock)
    if due == "expire":
        return _save(store, apply_expire(grant, now=clock))
    return grant


def expire_due_grants(store: HypermeshStore, *, now: datetime | None = None, tenant_id: uuid.UUID | None = None) -> int:
    """Worker: approved past active_until → expired. Proposed stays until plane resolve."""

    clock = now or datetime.now(UTC)
    changed = 0
    tenants = [tenant_id] if tenant_id is not None else list(store.privilege_grants)
    for tid in tenants:
        for grant in list(store.privilege_grants_for(tid).values()):
            refreshed = _refresh_grant(store, grant, now=clock)
            if refreshed.status != grant.status:
                changed += 1
    return changed


@router.post(
    "/v0/grants",
    response_model=PrivilegeGrantPublic,
    status_code=status.HTTP_200_OK,
    summary="Propose fyber.privilege_grant (site)",
    description=(
        "Site propose. Authorization: Bearer <spanopticon-machine-site-token>. "
        "incident_id required. asks must be non-empty. Token site_id is the sole scope. "
        "Idempotent on (site_id, incident_id, trace_id), or Idempotency-Key when set. "
        "No policy change until plane resolve. Site must not POST resolve "
        "(home offline mint stays site-local; no plane sync door)."
    ),
    openapi_extra={"security": _SITE_SECURITY},
)
async def propose_grant(request: Request, body: PrivilegeGrantCreate) -> PrivilegeGrantPublic:
    principal = _site_principal(request)
    require_token_site_id(principal, body.site_id)
    store = _store(request)
    try:
        idem = normalize_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if idem is not None:
        existing = store.privilege_grant_by_idempotency_key(principal.tenant_id, body.site_id, idem)
        if existing is not None:
            require_site_token_still_live(store, principal)
            return _public(existing)
    existing = store.privilege_grant_by_natural_key(
        principal.tenant_id, body.site_id, body.incident_id, body.trace_id
    )
    if existing is not None:
        require_site_token_still_live(store, principal)
        return _public(existing)
    grant = new_proposed_grant(tenant_id=principal.tenant_id, body=body, idempotency_key=idem)
    _save(store, grant)
    try:
        require_site_token_still_live(store, principal)
    except HTTPException:
        # The token was revoked (for example by an owner change) while this
        # request ran; drop the proposal it created.
        store.privilege_grants_for(principal.tenant_id).pop(grant.grant_id)
        raise
    return _public(grant)


@router.get(
    "/v0/grants",
    response_model=list[PrivilegeGrantPublic],
    summary="List grants for this site (narrow status)",
    description=(
        "Site only. status=proposed|approved is required. No unfiltered inbox. "
        "Optional incident_id narrows to one case for sync / hot-reload. "
        "Cross-tenant rows are not visible."
    ),
    openapi_extra={"security": _SITE_SECURITY},
)
async def list_grants(
    request: Request,
    status_filter: ListStatus = Query(..., alias="status"),
    incident_id: uuid.UUID | None = Query(default=None),
) -> list[PrivilegeGrantPublic]:
    principal = _site_principal(request)
    store = _store(request)
    expire_due_grants(store, tenant_id=principal.tenant_id)
    rows = [
        grant
        for grant in store.privilege_grants_for(principal.tenant_id).values()
        if grant.site_id == principal.site_id
        and grant.status == status_filter
        and (incident_id is None or grant.incident_id == incident_id)
    ]
    rows.sort(key=lambda grant: grant.requested_at, reverse=True)
    require_site_token_still_live(store, principal)
    return [_public(grant) for grant in rows]


@router.get(
    "/v0/grants/{grant_id}",
    response_model=PrivilegeGrantPublic,
    summary="Read one fyber.privilege_grant",
    description=(
        "Site machine token (same site) or plane operator (X-Tenant-ID / portal JWT). "
        "Cross-site id is 404. expired / revoked / denied / timed_out still return 200 for audit."
    ),
    openapi_extra={"security": _SITE_OR_PLANE},
)
async def get_grant(request: Request, grant_id: uuid.UUID) -> PrivilegeGrantPublic:
    grant = _refresh_grant(_store(request), _get_grant(request, grant_id))
    return _public(grant)


@router.post(
    "/v0/grants/{grant_id}/resolve",
    response_model=PrivilegeGrantPublic,
    summary="Mint or refuse a privilege grant",
    description=(
        "Signed-in human with operator:resolve, or purpose=service. Not a site token. "
        "Approve may amend asks down and clamp TTL. Never expand. "
        "break_glass requires auditor ticket reason_code: break_glass and notes_redacted. "
        "LLM is never resolved_by."
    ),
    openapi_extra={"security": _PLANE_SECURITY},
)
async def resolve_grant(
    request: Request, grant_id: uuid.UUID, body: PrivilegeGrantResolve
) -> PrivilegeGrantPublic:
    tenant_id = require_resolve_actor(request)
    store = _store(request)
    grant = _refresh_grant(store, _grant_or_404(store, tenant_id, grant_id))
    ticket_id = body.ticket_id or grant.ticket_id
    ticket_reason = _ticket_reason(store, tenant_id, ticket_id)
    if ticket_id is not None:
        ticket = store.auditor_tickets_for(tenant_id).get(ticket_id)
        if ticket is None or ticket.site_id != grant.site_id:
            if body.outcome == "approved" and (
                body.rails_profile == "break_glass" or grant.rails_profile_requested == "break_glass"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="break_glass approve requires auditor ticket reason_code: break_glass",
                )
    try:
        updated = apply_resolve(grant, body, ticket_reason_code=ticket_reason)
    except ValueError as exc:
        detail = str(exc)
        if detail == "conflicting resolve":
            raise HTTPException(status_code=409, detail=detail) from exc
        raise HTTPException(status_code=422, detail=detail) from exc
    _save(store, updated)
    return _public(updated)


@router.post(
    "/v0/grants/{grant_id}/revoke",
    response_model=PrivilegeGrantPublic,
    summary="Revoke an approved grant",
    description="Signed-in human with operator:resolve, or purpose=service. Policy returns to strict.",
    openapi_extra={"security": _PLANE_SECURITY},
)
async def revoke_grant(
    request: Request, grant_id: uuid.UUID, body: PrivilegeGrantRevoke
) -> PrivilegeGrantPublic:
    tenant_id = require_resolve_actor(request)
    store = _store(request)
    grant = _refresh_grant(store, _grant_or_404(store, tenant_id, grant_id))
    try:
        updated = apply_revoke(grant, body)
    except ValueError as exc:
        detail = str(exc)
        if detail == "conflicting revoke":
            raise HTTPException(status_code=409, detail=detail) from exc
        raise HTTPException(status_code=422, detail=detail) from exc
    _save(store, updated)
    return _public(updated)
