"""Read the original deposit binding and its frozen tax calculation together."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.bank_journal import Lookup
from hypermesh_service.data_credentials import CAPTURE_JOURNAL
from hypermesh_service.private_data import database, result

router = APIRouter()
CAPTURE = text("""
    SELECT b.status, b.currency, coalesce(b.checkout_reference, '') <> '' AS has_checkout,
           b.metadata->(split_part(b.metadata->>'payment_rail', '_', 1) || '_payment_intent_id')
               AS processor_reference,
           (SELECT jsonb_object_agg(key, value) FROM jsonb_each(b.metadata)
            WHERE key IN ('stripe_deposit', 'actor_sub', 'payment_rail', 'test_credit_available',
                'stripe_checkout_attempted_at', 'stripe_payer_wallet', 'stripe_tax_payable',
                'stripe_tax_allocation_policy', 'stripe_charge_id',
                'stripe_checkout_paid_total_cents', 'connect_transfer_enabled',
                'stripe_tax_capture_revision', 'stripe_tax_capture_posted_at')) AS metadata,
           o.revision_id, o.policy_version, o.tax_code, o.subtotal_cents,
           c.provider_id, c.tax_cents, c.total_cents, c.expires_at
    FROM billing_records b
    LEFT JOIN billing_tax_orders o ON o.billing_record_id=b.id AND o.tenant_id=b.tenant_id
    LEFT JOIN billing_tax_calculations c ON c.revision_id=o.revision_id
        AND c.tenant_id=o.tenant_id AND c.status='bound'
    WHERE b.tenant_id=:tenant AND b.id=:billing AND b.scope='lease'
      AND jsonb_typeof(b.metadata->'stripe_deposit')='object'
""")


def project(row, tenant, billing):
    if row is None:
        return None
    meta = row["metadata"]
    binding = meta["stripe_deposit"]
    if (binding.get("tenant_id") != str(tenant) or binding.get("billing_record_id") != str(billing)
            or row["has_checkout"] or "stripe_checkout_attempted_at" in meta):
        raise HTTPException(409, "Deposit capture scope requires reconciliation")
    reference = row["processor_reference"]
    if not isinstance(reference, str) or not reference or reference != binding.get("intent_id"):
        raise HTTPException(409, "Deposit processor reference requires reconciliation")
    payable = None
    if row["revision_id"] is not None:
        if row["provider_id"] is None:
            raise HTTPException(409, "Unbound deposit tax calculation")
        payable = dict(version=1, revision_id=str(row["revision_id"]), calculation_id=row["provider_id"],
                       subtotal_cents=row["subtotal_cents"], tax_cents=row["tax_cents"],
                       total_cents=row["total_cents"], expires_at=int(row["expires_at"].timestamp()),
                       policy_version=row["policy_version"], tax_code=row["tax_code"])
    if meta.get("stripe_tax_payable") != payable or binding.get("tax_payable") != payable:
        raise HTTPException(409, "Deposit tax payable requires reconciliation")
    return dict(status=row["status"], currency=row["currency"], metadata=meta, processor_reference=reference)


@router.post("/hypermesh/internal/payments/{tenant}/capture-journal")
def snapshot(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, CAPTURE_JOURNAL)
    billing = body.billing_id
    if not tenant.int or not billing.int:
        raise HTTPException(422, "Tenant and billing record required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            row = db.execute(CAPTURE, dict(tenant=tenant, billing=billing)).mappings().one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Deposit capture journal unavailable") from None
    return result(tenant_id=str(tenant), billing_id=str(billing), journal=project(row, tenant, billing))
