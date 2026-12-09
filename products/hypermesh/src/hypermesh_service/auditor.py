"""fyber.auditor.ticket/v0 — plane inbox + resolution intent.

Site receipt is actuation source of truth. Resolve is not an apply.
Ticket text is text_redacted / notes_redacted only. No prompts, packet
payloads, secrets, or renter chat. Hypermesh / Hyperme.sh plane door.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TICKET_SCHEMA = "fyber.auditor.ticket/v0"
REASON_CODE_RE = r"^[a-z][a-z0-9_]{0,63}$"
SUBJECT_KIND_RE = r"^[a-z][a-z0-9_]{0,31}$"
PATCH_ALLOWLIST: dict[str, frozenset[str]] = {
    "firewall.block_ip": frozenset({"ttl_s"}),
}
TTL_MIN = 1
TTL_MAX = 604800

Severity = Literal["info", "low", "medium", "high", "critical"]
TicketStatus = Literal["open", "resolved", "acked"]
Resolution = Literal["approved", "denied", "timed_out", "amended"]
UiActuation = Literal["not_blocked", "pending_intent", "timed_out_waiting", "acked"]


class AuditorExtraForbid(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class AuditorSubject(AuditorExtraForbid):
    """Site SubjectKind + value. No payload bodies."""

    kind: str = Field(..., pattern=SUBJECT_KIND_RE, min_length=1, max_length=32)
    value: str = Field(..., min_length=1, max_length=256)


class AuditorDisplay(AuditorExtraForbid):
    tool: Literal["firewall.block_ip", "firewall.unblock_ip"]
    subject: AuditorSubject
    ttl_s: int | None = Field(default=None, ge=TTL_MIN, le=TTL_MAX)


class AuditorTicketCreate(AuditorExtraForbid):
    ticket_schema: Literal["fyber.auditor.ticket/v0"] = Field(
        ..., alias="schema", serialization_alias="schema"
    )
    site_id: str = Field(..., min_length=2, max_length=128)
    trace_id: uuid.UUID
    receipt_id: uuid.UUID | None
    held_call_id: uuid.UUID
    reason_code: str = Field(..., pattern=REASON_CODE_RE, min_length=1, max_length=64)
    severity: Severity
    text_redacted: str = Field(..., min_length=1, max_length=1000)
    display: AuditorDisplay

    @field_validator("site_id")
    @classmethod
    def _normalize_site_id(cls, value: str) -> str:
        return str(value).strip().lower()


class AuditorResolve(AuditorExtraForbid):
    resolution: Resolution
    resolved_by: str = Field(..., min_length=1, max_length=256)
    patch: dict[str, Any] | None = None
    notes_redacted: str | None = Field(default=None, min_length=1, max_length=1000)


class AuditorAck(AuditorExtraForbid):
    receipt_id: uuid.UUID


class AuditorTicket(AuditorExtraForbid):
    """Ticket resource. site_acked_receipt_id is null until site ack."""

    ticket_schema: Literal["fyber.auditor.ticket/v0"] = Field(
        default=TICKET_SCHEMA, alias="schema", serialization_alias="schema"
    )
    ticket_id: uuid.UUID
    site_id: str
    tenant_id: uuid.UUID
    trace_id: uuid.UUID
    receipt_id: uuid.UUID | None
    held_call_id: uuid.UUID
    reason_code: str
    severity: Severity
    text_redacted: str
    display: AuditorDisplay
    status: TicketStatus = "open"
    resolution: Resolution | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    patch: dict[str, Any] | None = None
    notes_redacted: str | None = None
    site_acked_receipt_id: uuid.UUID | None = None
    created_at: datetime

    def to_public(self) -> AuditorTicketPublic:
        return AuditorTicketPublic.model_validate(
            self.model_dump(exclude={"tenant_id", "created_at"}, by_alias=True)
        )


class AuditorTicketPublic(AuditorExtraForbid):
    """Wire shape. No tenant_id — token site_id is the sole scope."""

    ticket_schema: Literal["fyber.auditor.ticket/v0"] = Field(
        default=TICKET_SCHEMA, alias="schema", serialization_alias="schema"
    )
    ticket_id: uuid.UUID
    site_id: str
    trace_id: uuid.UUID
    receipt_id: uuid.UUID | None
    held_call_id: uuid.UUID
    reason_code: str
    severity: Severity
    text_redacted: str
    display: AuditorDisplay
    status: TicketStatus
    resolution: Resolution | None
    resolved_by: str | None
    resolved_at: datetime | None
    patch: dict[str, Any] | None
    notes_redacted: str | None
    site_acked_receipt_id: uuid.UUID | None


def upsert_key(site_id: str, receipt_id: uuid.UUID | None, trace_id: uuid.UUID, reason_code: str) -> tuple:
    """Natural key: (site_id, receipt_id) when set; else (site_id, trace_id, reason_code)."""

    if receipt_id is not None:
        return ("receipt", site_id, receipt_id)
    return ("trace", site_id, trace_id, reason_code)


def ticket_upsert_key(ticket: AuditorTicket) -> tuple:
    return upsert_key(ticket.site_id, ticket.receipt_id, ticket.trace_id, ticket.reason_code)


def new_open_ticket(*, tenant_id: uuid.UUID, body: AuditorTicketCreate) -> AuditorTicket:
    now = datetime.now(UTC)
    return AuditorTicket(
        ticket_schema=TICKET_SCHEMA,
        ticket_id=uuid.uuid4(),
        site_id=body.site_id,
        tenant_id=tenant_id,
        trace_id=body.trace_id,
        receipt_id=body.receipt_id,
        held_call_id=body.held_call_id,
        reason_code=body.reason_code,
        severity=body.severity,
        text_redacted=body.text_redacted,
        display=body.display,
        status="open",
        resolution=None,
        resolved_by=None,
        resolved_at=None,
        patch=None,
        notes_redacted=None,
        site_acked_receipt_id=None,
        created_at=now,
    )


def validate_resolve_patch(display_tool: str, body: AuditorResolve) -> None:
    """Reject bad amended patches. Ticket must stay open when this raises."""

    patch = body.patch
    if body.resolution != "amended":
        if patch is not None:
            raise ValueError("patch is only allowed when resolution is amended")
        return
    if not isinstance(patch, dict) or not patch:
        raise ValueError("amended resolution requires a non-empty allowlisted patch")
    allowed = PATCH_ALLOWLIST.get(display_tool, frozenset())
    extra = set(patch) - allowed
    if not allowed or extra:
        raise ValueError("patch keys are not allowlisted for this display.tool")
    if "ttl_s" in patch:
        ttl = patch["ttl_s"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < TTL_MIN or ttl > TTL_MAX:
            raise ValueError("patch.ttl_s must be an integer 1–604800")


def resolve_same(ticket: AuditorTicket, body: AuditorResolve) -> bool:
    return (
        ticket.resolution == body.resolution
        and ticket.resolved_by == body.resolved_by
        and ticket.patch == body.patch
        and ticket.notes_redacted == body.notes_redacted
    )


def apply_resolve(ticket: AuditorTicket, body: AuditorResolve, *, now: datetime | None = None) -> AuditorTicket:
    validate_resolve_patch(ticket.display.tool, body)
    if ticket.status == "open":
        return ticket.model_copy(
            update={
                "status": "resolved",
                "resolution": body.resolution,
                "resolved_by": body.resolved_by,
                "resolved_at": now or datetime.now(UTC),
                "patch": body.patch,
                "notes_redacted": body.notes_redacted,
            }
        )
    if ticket.status in {"resolved", "acked"} and resolve_same(ticket, body):
        return ticket
    raise ValueError("conflicting resolve")


def apply_ack(ticket: AuditorTicket, receipt_id: uuid.UUID) -> AuditorTicket:
    if ticket.status == "open":
        raise ValueError("ack is only valid from resolved")
    if ticket.status == "resolved":
        return ticket.model_copy(
            update={"status": "acked", "site_acked_receipt_id": receipt_id}
        )
    if ticket.status == "acked" and ticket.site_acked_receipt_id == receipt_id:
        return ticket
    raise ValueError("conflicting ack")


def ui_actuation_state(ticket: AuditorTicket | AuditorTicketPublic) -> UiActuation:
    """UI must not claim blocked from resolve alone.

    pending_intent after approved/denied/amended resolve, before ack.
    timed_out_waiting after timed_out resolve, before ack.
    acked means look at the apply/observe receipt — this door does not claim blocked.
    """

    if ticket.status == "open":
        return "not_blocked"
    if ticket.status == "resolved":
        if ticket.resolution == "timed_out":
            return "timed_out_waiting"
        return "pending_intent"
    return "acked"
