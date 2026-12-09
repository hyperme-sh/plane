"""fyber.auditor v0 HTTP door.

Public gateway path: /api/v1/auditor/v0/tickets (Hypermesh / Hyperme.sh).
Contract verbs stay /v0/tickets behind that product prefix. No collection,
no /route, no callbacks, no prompt/packet bodies.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, status

from hypermesh_service.auditor import (
    AuditorAck,
    AuditorResolve,
    AuditorTicket,
    AuditorTicketCreate,
    AuditorTicketPublic,
    apply_ack,
    apply_resolve,
    new_open_ticket,
    upsert_key,
)
from hypermesh_service.domain.models import looks_like_site_machine_token
from hypermesh_service.operator_auth import require_plane_operator, require_resolve_actor
from hypermesh_service.site_auth import (
    bearer_secret,
    require_site_machine_token,
    require_site_token_still_live,
    require_token_site_id,
)
from hypermesh_service.store import HypermeshStore, new_seeded_store

router = APIRouter(prefix="/auditor", tags=["fyber.auditor"])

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


def _ticket_or_404(store: HypermeshStore, tenant_id: uuid.UUID, ticket_id: uuid.UUID) -> AuditorTicket:
    ticket = store.auditor_tickets_for(tenant_id).get(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


def _site_ticket_or_404(request: Request, ticket_id: uuid.UUID) -> AuditorTicket:
    principal = _site_principal(request)
    store = _store(request)
    ticket = _ticket_or_404(store, principal.tenant_id, ticket_id)
    if ticket.site_id != principal.site_id:
        raise HTTPException(status_code=404, detail="Ticket not found")
    require_site_token_still_live(store, principal)
    return ticket


def _get_ticket(request: Request, ticket_id: uuid.UUID) -> AuditorTicket:
    secret = bearer_secret(request)
    if secret is not None and looks_like_site_machine_token(secret):
        return _site_ticket_or_404(request, ticket_id)
    tenant_id = require_plane_operator(request)
    return _ticket_or_404(_store(request), tenant_id, ticket_id)


def _public(ticket: AuditorTicket) -> AuditorTicketPublic:
    return ticket.to_public()


@router.post(
    "/v0/tickets",
    response_model=AuditorTicketPublic,
    status_code=status.HTTP_200_OK,
    summary="Create fyber.auditor ticket (idempotent upsert)",
    description=(
        "Site create. Authorization: Bearer <spanopticon-machine-site-token>. "
        "Upsert key is (site_id, receipt_id) when receipt_id is set, else "
        "(site_id, trace_id, reason_code). Token site_id is the sole scope."
    ),
    openapi_extra={"security": _SITE_SECURITY},
)
async def create_ticket(request: Request, body: AuditorTicketCreate) -> AuditorTicketPublic:
    principal = _site_principal(request)
    require_token_site_id(principal, body.site_id)
    store = _store(request)
    key = upsert_key(body.site_id, body.receipt_id, body.trace_id, body.reason_code)
    existing = store.auditor_ticket_by_upsert_key(principal.tenant_id, key)
    if existing is not None:
        require_site_token_still_live(store, principal)
        return _public(existing)
    ticket = new_open_ticket(tenant_id=principal.tenant_id, body=body)
    tickets = store.auditor_tickets_for(principal.tenant_id)
    tickets[ticket.ticket_id] = ticket
    try:
        require_site_token_still_live(store, principal)
    except HTTPException:
        # The token was revoked (for example by an owner change) while this
        # request ran; drop the ticket it created.
        tickets.pop(ticket.ticket_id)
        raise
    return _public(ticket)


@router.get(
    "/v0/tickets/{ticket_id}",
    response_model=AuditorTicketPublic,
    summary="Read one fyber.auditor ticket",
    description=(
        "Site machine token (same site) or plane operator (X-Tenant-ID / portal JWT). "
        "Cross-site id is 404. No collection list."
    ),
    openapi_extra={"security": _SITE_OR_PLANE},
)
async def get_ticket(request: Request, ticket_id: uuid.UUID) -> AuditorTicketPublic:
    return _public(_get_ticket(request, ticket_id))


@router.post(
    "/v0/tickets/{ticket_id}/resolve",
    response_model=AuditorTicketPublic,
    summary="Record plane resolution intent",
    description=(
        "Signed-in human with operator:resolve, or purpose=service. Not a site token. "
        "Valid from open. Identical replay returns the same ticket. "
        "UI must not claim blocked from this call alone."
    ),
    openapi_extra={"security": _PLANE_SECURITY},
)
async def resolve_ticket(
    request: Request, ticket_id: uuid.UUID, body: AuditorResolve
) -> AuditorTicketPublic:
    tenant_id = require_resolve_actor(request)
    store = _store(request)
    ticket = _ticket_or_404(store, tenant_id, ticket_id)
    try:
        updated = apply_resolve(ticket, body)
    except ValueError as exc:
        detail = str(exc)
        if detail == "conflicting resolve":
            raise HTTPException(status_code=409, detail=detail) from exc
        raise HTTPException(status_code=422, detail=detail) from exc
    store.auditor_tickets_for(tenant_id)[ticket.ticket_id] = updated
    return _public(updated)


@router.post(
    "/v0/tickets/{ticket_id}/ack",
    response_model=AuditorTicketPublic,
    summary="Site ack after apply/observe receipt",
    description=(
        "Site-only. receipt_id is the new apply/observe receipt, not the held "
        "create receipt. Valid from resolved. Actuation SoT stays on the site receipt."
    ),
    openapi_extra={"security": _SITE_SECURITY},
)
async def ack_ticket(request: Request, ticket_id: uuid.UUID, body: AuditorAck) -> AuditorTicketPublic:
    ticket = _site_ticket_or_404(request, ticket_id)
    try:
        updated = apply_ack(ticket, body.receipt_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    store = _store(request)
    tickets = store.auditor_tickets_for(ticket.tenant_id)
    tickets[ticket.ticket_id] = updated
    try:
        _site_principal(request)
    except HTTPException:
        # The token was revoked while this request ran. Put the ticket back
        # unless another write already replaced this request's ack.
        if tickets.get(ticket.ticket_id) == updated:
            tickets[ticket.ticket_id] = ticket
        raise
    return _public(updated)
