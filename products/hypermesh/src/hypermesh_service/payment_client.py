"""Hypermesh lease price and payment-owner client."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from typing import NoReturn, Protocol

import httpx
from fastapi import HTTPException

from controlplane_api.config import settings
from hypermesh_service.domain.lease_pricing import lease_amount_cents as _lease_amount_cents


class PaymentClient(Protocol):
    async def create_lease_payment(self, **kwargs: object) -> object: ...
    async def read_lease_payment(self, **kwargs: object) -> dict | None: ...
    async def payment_status(self, **kwargs: object) -> CheckoutStatus: ...
    async def settle_test_credit(self, **kwargs: object) -> None: ...
    async def uncharge_undelivered(self, **kwargs: object) -> None: ...


class PaymentCheckoutError(Exception):
    def __init__(self, *, status_code: int, code: str, error: str = "") -> None:
        self.status_code = status_code
        self.code = code
        self.error = error


@dataclass(frozen=True)
class LeasePaymentResult:
    billing_record_id: uuid.UUID
    amount_cents: int
    test_credit_available: bool = False


@dataclass(frozen=True)
class CheckoutStatus:
    status: str


def provider_base_url() -> str:
    # Existing deployments set one of the two URL aliases. Each is an explicit
    # operator choice. An explicitly empty provider URL disables the adapter.
    for key in ("HYPERMESH_PAYMENT_PROVIDER_URL", "PAYMENT_SERVICE_URL", "PAYMENT_SERVICE_BASE_URL"):
        if key in os.environ:
            return os.environ[key].strip().rstrip("/")
    return ""


def payment_owner_configured() -> bool:
    return bool(provider_base_url())


def billing_available() -> bool:
    return payment_owner_configured()


def payment_checkout_errors() -> tuple[type[Exception], ...]:
    return (PaymentCheckoutError,)


_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,80}")
_CHECKOUT_STATUSES = {
    "pending": "pending",
    "succeeded": "paid",
    "failed": "expired",
    "canceled": "expired",
    "refunded": "refunded",
    "refund_required": "pending",
}


def typed_checkout_error(status_code: int, body: dict[str, object] | None) -> PaymentCheckoutError:
    code = {409: "payment_conflict", 410: "payment_expired"}.get(
        status_code, "lease_create_failed"
    )
    error = "HTTPStatusError"
    if isinstance(body, dict):
        raw_code, raw_error = body.get("code"), body.get("error")
        if isinstance(raw_code, str) and _ERROR_CODE.fullmatch(raw_code):
            code = raw_code
        if isinstance(raw_error, str) and _ERROR_NAME.fullmatch(raw_error):
            error = raw_error
    return PaymentCheckoutError(
        status_code=status_code if 400 <= status_code < 500 else 503,
        code=code,
        error=error,
    )


def _payment_response(response: httpx.Response) -> dict[str, object]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.is_success:
        raise typed_checkout_error(response.status_code, body)
    if not isinstance(body, dict):
        raise PaymentCheckoutError(status_code=409, code="payment_response_mismatch")
    return body


def configured_currency():
    from hypermesh_service.lease_checkout import checkout_window

    checkout_window()
    currency = os.environ.get("PAYMENT_LEASE_CURRENCY", "usd")
    if currency not in {"usd", "usdc"}:
        raise ValueError("Unsupported lease currency")
    if (
        currency == "usdc"
        and os.environ.get("PAYMENT_POST_V0_STABLECOIN_ENABLED") != "true"
    ):
        raise ValueError("USDC requires the post-v0 stablecoin switch")
    return currency


def lease_amount_cents(
    *, kind, reserved_hours, loaded_hour_min_cents=None, hourly_rate_cents=None
):
    return _lease_amount_cents(
        kind=kind,
        reserved_hours=reserved_hours,
        loaded_hour_min_cents=loaded_hour_min_cents,
        hourly_rate_cents=hourly_rate_cents,
    )


class HttpPaymentClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.internal_token = settings.payment_internal_token
        self.currency = configured_currency()

    async def create_lease_payment(
        self, *, tenant_id, authorization, amount_cents, metadata
    ):
        lease_id = metadata.get("lease_id")
        if not lease_id:
            raise PaymentCheckoutError(status_code=422, code="payment_idempotency_required")
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/payments/{self.currency}/lease-payments",
                headers={
                    "X-Tenant-ID": str(tenant_id),
                    "Authorization": authorization,
                    "Idempotency-Key": str(lease_id),
                },
                json={"amount_cents": amount_cents, "metadata": metadata},
            )
        data = _payment_response(response)
        if self.currency == "usd" and (
            data.get("currency") != "usd"
            or type(data.get("amount_cents")) is not int
            or data["amount_cents"] != amount_cents
        ):
            raise PaymentCheckoutError(status_code=409, code="payment_response_mismatch")
        return LeasePaymentResult(
            billing_record_id=uuid.UUID(str(data["billing_record_id"])),
            amount_cents=int(data["amount_cents"]),
            test_credit_available=(
                self.currency == "usdc" and data.get("test_credit_available") is True
            ),
        )

    async def payment_status(
        self, *, tenant_id, authorization, billing_record_id, expected_amount_cents=None
    ):
        if self.currency != "usd":
            raise PaymentCheckoutError(status_code=409, code="payment_currency_mismatch")
        if not authorization or not authorization.strip():
            raise PaymentCheckoutError(status_code=401, code="payment_authorization_required")
        headers = {"X-Tenant-ID": str(tenant_id), "Authorization": authorization}
        url = f"{self.base_url}/api/v1/payments/usd/lease-payments/{billing_record_id}"
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.get(url, headers=headers)
        data = _payment_response(response)
        amount = data.get("amount_cents")
        owner_status = data.get("status")
        if (
            data.get("billing_record_id") != str(billing_record_id)
            or data.get("currency") != "usd"
            or type(amount) is not int
            or amount < 0
            or (expected_amount_cents is not None and amount != expected_amount_cents)
            or not isinstance(owner_status, str)
            or owner_status not in _CHECKOUT_STATUSES
        ):
            raise PaymentCheckoutError(status_code=409, code="payment_response_mismatch")
        return CheckoutStatus(status=_CHECKOUT_STATUSES[owner_status])

    async def read_lease_payment(self, *, tenant_id, lease_id):
        if not self.internal_token.strip():
            raise HTTPException(503, "Payment owner credential required")
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.get(
                f"{self.base_url}/api/v1/payments/internal/leases/{lease_id}/payment",
                headers={
                    "X-Internal-Token": self.internal_token,
                    "X-Tenant-ID": str(tenant_id),
                },
            )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def settle_test_credit(self, *, tenant_id, authorization, billing_record_id):
        if self.currency != "usdc":
            raise ValueError("Test credit unavailable for USD lease payments")
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/payments/usdc/lease-payments/{billing_record_id}/test-credit",
                headers={"X-Tenant-ID": str(tenant_id), "Authorization": authorization},
            )
        if not response.is_success:
            _payment_response(response)

    async def uncharge_undelivered(self, *, idempotency_key=None, **kwargs):
        if not self.internal_token.strip():
            raise HTTPException(503, "Payment owner credential required")
        tenant_id = kwargs.pop("tenant_id")
        billing_id = kwargs.pop("billing_record_id")
        body = {
            key: (value.isoformat() if hasattr(value, "isoformat") else value)
            for key, value in kwargs.items()
            if value is not None
        }
        headers = {
            "X-Internal-Token": self.internal_token,
            "X-Tenant-ID": str(tenant_id),
        }
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/payments/billing-records/{billing_id}/undelivered",
                headers=headers,
                json=body,
            )
        response.raise_for_status()


class _FakePaymentDelegate:
    def __init__(self) -> None:
        self._checkout_rows: dict[tuple[object, object], dict[str, object]] = {}


class FakePaymentClient:
    """Explicit unit fixture; owner answers are independent of event payloads."""

    def __init__(self, *args, **kwargs):
        self.actor_sub = kwargs.pop("actor_sub", None)
        self.currency = kwargs.get("currency", "usdc")
        self.refund_keys: set[str] = set()
        self.owner_records: dict[tuple[str, str], dict] = {}
        self.calls: list[dict] = []
        self.uncharges: list[dict] = []
        self._offer_results: list[LeasePaymentResult] = []
        self.delegate = _FakePaymentDelegate()

    async def create_lease_payment(self, **kwargs):
        self.calls.append(dict(kwargs))
        billing_record_id = uuid.uuid4()
        amount_cents = int(kwargs["amount_cents"])
        metadata = kwargs.get("metadata") or {}
        lease_id = metadata.get("lease_id", str(uuid.uuid4()))
        self.owner_records.setdefault(
            (str(kwargs["tenant_id"]), lease_id),
            {
                "tenant_id": str(kwargs["tenant_id"]),
                "lease_id": lease_id,
                "billing_record_id": str(billing_record_id),
                "status": "pending" if self.currency == "usd" else "succeeded",
                "amount_cents": amount_cents,
                "currency": self.currency,
                "actor_sub": self.actor_sub,
                "test_credit_available": False,
            },
        )
        result = LeasePaymentResult(
            billing_record_id=billing_record_id,
            amount_cents=amount_cents,
            test_credit_available=False,
        )
        self._offer_results.append(result)
        return result

    async def payment_status(self, **kwargs):
        tenant_id = kwargs["tenant_id"]
        billing_record_id = kwargs["billing_record_id"]
        override = self.delegate._checkout_rows.get((tenant_id, billing_record_id))
        record = self._record(tenant_id, billing_record_id)
        row = override or record
        if row is None:
            return CheckoutStatus(status="unknown" if override is None else "pending")
        return CheckoutStatus(status=str(row.get("status") or "pending"))

    def _record(self, tenant_id, billing_record_id):
        for row in self.owner_records.values():
            if row["tenant_id"] == str(tenant_id) and row["billing_record_id"] == str(
                billing_record_id
            ):
                return row
        return None

    async def read_lease_payment(self, *, tenant_id, lease_id):
        return self.owner_records.get((str(tenant_id), str(lease_id)))

    async def uncharge_undelivered(self, *, idempotency_key=None, **kwargs):
        if idempotency_key is not None and idempotency_key in self.refund_keys:
            return
        delivered = int(kwargs.get("delivered_cents") or 0)
        reserved = int(kwargs.get("reserved_cents") or 0)
        recorded = dict(kwargs)
        recorded.setdefault("charged_cents", delivered)
        recorded.setdefault("refund_cents", max(reserved - delivered, 0))
        if idempotency_key is not None:
            recorded["idempotency_key"] = idempotency_key
        self.uncharges.append(recorded)
        if idempotency_key is not None:
            self.refund_keys.add(idempotency_key)

    async def settle_test_credit(self, **kwargs: object) -> None:
        return None


class UnavailablePaymentClient:
    async def payment_status(self, **kwargs):
        raise HTTPException(503, "Payment provider is not configured")

    async def read_lease_payment(self, **kwargs):
        raise HTTPException(503, "Payment owner is not configured")

    async def create_lease_payment(self, **kwargs: object) -> NoReturn:
        raise HTTPException(503, "Payment owner is not configured")

    async def settle_test_credit(self, **kwargs: object) -> None:
        raise HTTPException(503, "Payment owner is not configured")

    async def uncharge_undelivered(self, **kwargs: object) -> None:
        raise HTTPException(503, "Payment owner is not configured")


def resolve_payment_client(override: PaymentClient | None = None) -> PaymentClient:
    if override is not None:
        return override
    configured_currency()
    base = provider_base_url()
    if base:
        return HttpPaymentClient(base)
    return UnavailablePaymentClient()


__all__ = [
    "FakePaymentClient",
    "HttpPaymentClient",
    "LeasePaymentResult",
    "PaymentCheckoutError",
    "PaymentClient",
    "billing_available",
    "lease_amount_cents",
    "payment_checkout_errors",
    "payment_owner_configured",
    "resolve_payment_client",
    "typed_checkout_error",
]
