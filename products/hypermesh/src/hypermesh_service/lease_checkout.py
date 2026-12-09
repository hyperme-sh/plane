"""USD card payment projection after the owner commits its pending lease binding."""

from datetime import UTC, datetime, timedelta
import os
from fastapi import HTTPException
from hypermesh_service.domain.models import Lease, LeaseStatus


class LeaseCheckout(Lease):
    payment_status: str | None = None
    checkout_expires_at: datetime | None = None


def checkout_window():
    value = int(os.environ.get("PAYMENT_LEASE_CHECKOUT_TIMEOUT_SECONDS", "1800"))
    if not 60 <= value <= 86400:
        raise ValueError("Checkout timeout must be between 60 and 86400 seconds")
    return timedelta(seconds=value)


def checkout_deadline(lease):
    frozen = (lease.creation_intent or {}).get("checkout_expires_at")
    deadline = (
        datetime.fromisoformat(frozen)
        if frozen
        else lease.created_at + checkout_window()
    )
    if lease.contract_until is not None:
        deadline = min(deadline, lease.contract_until)
    return deadline


def checkout_expired(lease, now=None):
    return (now or datetime.now(UTC)) >= checkout_deadline(lease)


async def present_checkout(lease, payment, authorization, *, create=True):
    projection = LeaseCheckout.model_validate(lease.model_dump())
    if (
        lease.self_use
        or lease.accounting_backend is not None
        or lease.payment_currency != "usd"
        or lease.billing_record_id is None
    ):
        return projection
    args = dict(
        tenant_id=lease.tenant_id,
        authorization=authorization,
        billing_record_id=lease.billing_record_id,
        expected_amount_cents=(
            (lease.creation_intent or {}).get("amount_cents")
            if lease.status is LeaseStatus.OFFERED
            else None
        ),
    )
    if create and lease.status is LeaseStatus.OFFERED and checkout_expired(lease):
        raise HTTPException(410, "Lease payment expired")
    result = await payment.payment_status(**args)
    status = result.status
    if status == "succeeded":
        status = "paid"
    if status == "pending" and lease.status is LeaseStatus.OFFERED and checkout_expired(lease):
        status = "expired"
    return projection.model_copy(update={
        "payment_status": status,
        "checkout_expires_at": checkout_deadline(lease),
    })
