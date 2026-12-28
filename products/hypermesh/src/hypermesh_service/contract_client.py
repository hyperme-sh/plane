"""AIuditor contract fulfill. A settled lease payment auto-signs when no human-signed row exists.

Each failure names the step. The old catch-all detail hid whether meta,
the writer check, or fulfill was what returned the error.

Missing owner URL or token fails closed. No local contract minting or HTTP call.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from dataclasses import dataclass, field
from typing import NoReturn, Protocol

import httpx
from fastapi import HTTPException

from hypermesh_service.aiuditor_writer import WRITER_MISMATCH, require_writer

logger = logging.getLogger(__name__)

CODE_AIUDITOR_UNREACHABLE = "aiuditor_unreachable"
CODE_AIUDITOR_WRITER_MISMATCH = "aiuditor_writer_mismatch"
CODE_AIUDITOR_AUTH = "aiuditor_auth"
CODE_AIUDITOR_META_REJECTED = "aiuditor_meta_rejected"
CODE_AIUDITOR_FULFILL_REJECTED = "aiuditor_fulfill_rejected"
CODE_AIUDITOR_BAD_RESPONSE = "aiuditor_bad_response"
CODE_AIUDITOR_TOKEN_UNSET = "aiuditor_token_unset"

_DETAIL = {
    CODE_AIUDITOR_UNREACHABLE: "aiuditor unreachable",
    CODE_AIUDITOR_WRITER_MISMATCH: "aiuditor writer mismatch",
    CODE_AIUDITOR_AUTH: "aiuditor auth failed",
    CODE_AIUDITOR_META_REJECTED: "aiuditor meta rejected the checkout check",
    CODE_AIUDITOR_FULFILL_REJECTED: "aiuditor fulfill rejected the checkout contract",
    CODE_AIUDITOR_BAD_RESPONSE: "aiuditor returned an unusable body",
    CODE_AIUDITOR_TOKEN_UNSET: "aiuditor owner service is not configured",
}
_TOKEN_UNSET_LOG = "AIUDITOR_SERVICE_URL is set but AIUDITOR_INTERNAL_TOKEN is empty"
_AUTH_STATUS = frozenset({401, 403})


class AiuditorCallError(HTTPException):
    """Typed checkout failure. ``aiuditor_code`` is the lease response code."""

    def __init__(self, code: str):
        self.aiuditor_code = code
        super().__init__(status_code=503, detail=_DETAIL[code])


def _reject(
    step: str,
    code: str,
    *,
    status: int | None,
    exc: BaseException | None = None,
) -> NoReturn:
    logger.warning(
        "aiuditor checkout step=%s http_status=%s code=%s",
        step,
        "none" if status is None else status,
        code,
    )
    err = AiuditorCallError(code)
    if exc is None:
        raise err
    raise err from exc


class ContractClient(Protocol):
    async def fulfill(
        self,
        *,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        reserved_hours: int,
        renter_subject: str,
        host_subject: str,
        contract_id: uuid.UUID | None = None,
        meters: list[str] | None = None,
        dispute_tip: str | None = None,
    ) -> uuid.UUID: ...

    def take_acknowledged_until(self, contract_id: uuid.UUID) -> datetime | None: ...


def _classify_http(step: str, status: int) -> None:
    if status < 400:
        return
    if status in _AUTH_STATUS:
        _reject(step, CODE_AIUDITOR_AUTH, status=status)
    if step == "meta":
        _reject(step, CODE_AIUDITOR_META_REJECTED, status=status)
    _reject(step, CODE_AIUDITOR_FULFILL_REJECTED, status=status)


class HttpContractClient:
    meta_path = "/api/v1/aiuditor/meta"
    fulfill_path = "/api/v1/aiuditor/contracts/fulfill"
    rail: str | None = None

    def validate_meta(self, body):
        require_writer(body.get("writer"))

    def validate_payload(self, payload):
        pass

    def matches_accounting(self, body):
        return body.get("rail") == self.rail

    def validate_record(self, body):
        pass

    def minimum_remaining(self, reserved_hours):
        return timedelta(hours=reserved_hours) - timedelta(minutes=5)

    def __init__(
        self,
        base_url: str,
        *,
        internal_token: str,
        expected_rail: str | None = None,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.rail = expected_rail or self.rail
        if not self.rail and not isinstance(self, InternalCheckoutClient):
            raise ValueError("An explicit contract authority rail is required")
        self._base = base_url.rstrip("/")
        self._token = internal_token
        self._timeout = timeout_s
        self._transport = transport
        self._ack_until: dict[uuid.UUID, list[datetime]] = {}

    def take_acknowledged_until(self, contract_id):
        expiries = self._ack_until.get(contract_id)
        if not expiries:
            return None
        expiry = expiries.pop()
        if not expiries:
            del self._ack_until[contract_id]
        return expiry

    async def fulfill(
        self,
        *,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        reserved_hours: int,
        renter_subject: str,
        host_subject: str,
        contract_id: uuid.UUID | None = None,
        meters: list[str] | None = None,
        dispute_tip: str | None = None,
    ) -> uuid.UUID:
        payload: dict[str, object] = {
            "lease_id": str(lease_id),
            "reserved_hours": reserved_hours,
            "renter_subject": renter_subject,
            "host_subject": host_subject,
            "meters": meters or ["wall_time", "capacity_block"],
        }
        if contract_id is not None:
            payload["contract_id"] = str(contract_id)
        if dispute_tip:
            payload["dispute_tip"] = dispute_tip
        self.validate_payload(payload)
        headers = {
            "X-Tenant-ID": str(tenant_id),
            "X-Internal-Token": self._token,
            "Idempotency-Key": str(lease_id),
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                try:
                    meta = await client.get(
                        f"{self._base}{self.meta_path}",
                        headers=headers,
                    )
                except httpx.HTTPError as exc:
                    _reject("meta", CODE_AIUDITOR_UNREACHABLE, status=None, exc=exc)
                _classify_http("meta", meta.status_code)
                try:
                    meta_body = meta.json()
                except ValueError as exc:
                    _reject(
                        "meta",
                        CODE_AIUDITOR_BAD_RESPONSE,
                        status=meta.status_code,
                        exc=exc,
                    )
                if not isinstance(meta_body, dict):
                    _reject("meta", CODE_AIUDITOR_BAD_RESPONSE, status=meta.status_code)
                try:
                    self.validate_meta(meta_body)
                except HTTPException as exc:
                    if exc.detail == WRITER_MISMATCH:
                        _reject(
                            "meta",
                            CODE_AIUDITOR_WRITER_MISMATCH,
                            status=meta.status_code,
                            exc=exc,
                        )
                    raise
                try:
                    response = await client.post(
                        f"{self._base}{self.fulfill_path}",
                        headers=headers,
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    _reject("fulfill", CODE_AIUDITOR_UNREACHABLE, status=None, exc=exc)
        except httpx.HTTPError as exc:
            _reject("client", CODE_AIUDITOR_UNREACHABLE, status=None, exc=exc)
        _classify_http("fulfill", response.status_code)
        try:
            body = response.json()
            resolved = uuid.UUID(str(body["id"]))
            parties = {(p["role"], p["subject"]) for p in body["parties"] if p["role"] in {"renter", "host"}}
            until = datetime.fromisoformat(body["until"])
            signed_at = datetime.fromisoformat(body["signed_at"])
            if (uuid.UUID(body["tenant_id"]) != tenant_id
                    or uuid.UUID(body["lease_id"]) != lease_id
                    or (contract_id is not None and resolved != contract_id)
                    or body["status"] != "signed" or not self.matches_accounting(body)
                    or not body.get("signed_by") or not body.get("signed_at")
                    or signed_at.tzinfo is None or signed_at > datetime.now(UTC) + timedelta(minutes=5)
                    or signed_at >= until
                    or until.tzinfo is None or until <= datetime.now(UTC)
                    or until < datetime.now(UTC) + self.minimum_remaining(reserved_hours)
                    or {("renter", renter_subject), ("host", host_subject)} != parties
                    or set(body["meters"]) != set(payload["meters"])):
                raise ValueError("Owner contract does not bind this lease")
            self.validate_record(body)
            self._ack_until.setdefault(resolved, []).append(until)
            return resolved
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            _reject(
                "fulfill",
                CODE_AIUDITOR_BAD_RESPONSE,
                status=response.status_code,
                exc=exc,
            )


@dataclass
class FakeContractClient:
    """Explicit test stand-in. Missing production configuration never selects it."""

    calls: list[dict[str, object]] = field(default_factory=list)
    fail: bool = False
    _ack_until: dict[uuid.UUID, list[datetime]] = field(default_factory=dict)

    def take_acknowledged_until(self, contract_id):
        expiries = self._ack_until.get(contract_id)
        if not expiries:
            return None
        expiry = expiries.pop()
        if not expiries:
            del self._ack_until[contract_id]
        return expiry

    async def fulfill(
        self,
        *,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        reserved_hours: int,
        renter_subject: str,
        host_subject: str,
        contract_id: uuid.UUID | None = None,
        meters: list[str] | None = None,
        dispute_tip: str | None = None,
    ) -> uuid.UUID:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "lease_id": lease_id,
                "reserved_hours": reserved_hours,
                "renter_subject": renter_subject,
                "host_subject": host_subject,
                "contract_id": contract_id,
                "meters": meters or ["wall_time", "capacity_block"],
                "dispute_tip": dispute_tip,
            }
        )
        if self.fail:
            _reject("fulfill", CODE_AIUDITOR_FULFILL_REJECTED, status=None)
        resolved = contract_id or uuid.uuid4()
        self._ack_until.setdefault(resolved, []).append(datetime.now(UTC) + timedelta(hours=reserved_hours))
        return resolved


class TokenUnsetContractClient:
    """Owner URL or service credential is unset. Never calls AIuditor."""

    async def fulfill(
        self,
        *,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        reserved_hours: int,
        renter_subject: str,
        host_subject: str,
        contract_id: uuid.UUID | None = None,
        meters: list[str] | None = None,
        dispute_tip: str | None = None,
    ) -> uuid.UUID:
        _reject("config", CODE_AIUDITOR_TOKEN_UNSET, status=None)


def misconfigured_contract_code(client: object) -> str | None:
    """``/ready`` flag. None when this client is not the unconfigured-owner stand-in."""

    if isinstance(client, TokenUnsetContractClient):
        return CODE_AIUDITOR_TOKEN_UNSET
    return None


class InternalCheckoutClient(HttpContractClient):
    """AIuditor native accounting, without a payment provider."""
    rail = None

    def matches_accounting(self, body):
        return body.get("accounting_backend") == "internal" and body.get("rail") is None


class PaidCheckoutClient(HttpContractClient):
    fulfill_path = "/api/v1/aiuditor/contracts/paid/fulfill"


def resolve_contract_client(override: ContractClient | None = None) -> ContractClient:
    if override is not None:
        return override
    base = (os.environ.get("AIUDITOR_SERVICE_URL") or "").strip()
    rail = (os.environ.get("AIUDITOR_CONTRACT_RAIL") or "").strip()
    backend = os.environ.get("AIUDITOR_CONTRACT_BACKEND", "").strip()
    if backend and (backend != "internal" or rail or "AIUDITOR_PAID_CHECKOUT_TOKEN" in os.environ):
        return TokenUnsetContractClient()
    if rail == "usdc" or "AIUDITOR_PAID_CHECKOUT_TOKEN" in os.environ:
        token = (os.environ.get("AIUDITOR_PAID_CHECKOUT_TOKEN") or "").strip()
        if not rail or not base or len(token) < 32:
            return TokenUnsetContractClient()
        return PaidCheckoutClient(base, internal_token=token, expected_rail=rail)
    token = (os.environ.get("AIUDITOR_INTERNAL_TOKEN") or "").strip()
    if not base:
        logger.error("AIUDITOR_SERVICE_URL is empty; owner contract resolution is disabled")
        return TokenUnsetContractClient()
    if not token:
        logger.error(_TOKEN_UNSET_LOG)
        return TokenUnsetContractClient()
    if backend == "internal":
        return InternalCheckoutClient(base, internal_token=token)
    if not rail:
        logger.error("AIUDITOR_CONTRACT_RAIL is empty; owner contract resolution is disabled")
        return TokenUnsetContractClient()
    return HttpContractClient(base, internal_token=token, expected_rail=rail)
