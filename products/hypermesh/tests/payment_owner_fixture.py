"""Explicit settled owner records for lease unit fixtures."""

from hypermesh_service.payment_client import FakePaymentClient


def settled_payment(lease, payment=None, *, amount_cents=1800):
    payment = payment or FakePaymentClient()
    payment.owner_records[(str(lease.tenant_id), str(lease.id))] = {
        "tenant_id": str(lease.tenant_id),
        "lease_id": str(lease.id),
        "billing_record_id": str(lease.billing_record_id),
        "status": "succeeded",
        "amount_cents": amount_cents,
        "currency": "usd",
        "actor_sub": str(lease.renter_user_id),
    }
    return payment
