"""Begin a card attempt on the authorized tenant billing transaction."""
import json
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import Connection, text

from hypermesh_service.payment_card_mix import card_mix


def _locked_quote(db, tenant, billing, platform):
    keys = dict(tenant=tenant, billing=billing)
    row = db.execute(text("""
        SELECT user_id, amount, metadata, status FROM billing_records
        WHERE tenant_id=:tenant AND id=:billing AND scope='lease'
          AND currency='usd' AND payment_type='fiat_usd' FOR UPDATE
    """), keys).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "USD lease payment not found")
    meta = row["metadata"]
    quote = dict(tenant_id=str(tenant), billing_record_id=str(billing),
                 user_id=str(row["user_id"]), payment_rail="fiat_usd")
    for field in ("organization_id", "lease_id", "actor_sub"):
        if not meta.get(field):
            raise HTTPException(409, "Incomplete lease payment quote")
        quote[field] = meta[field]
    if meta.get("buyer_use") is not None:
        quote["buyer_use"] = meta["buyer_use"]
    if platform is not None:
        quote["stripe_platform_id"] = platform
    return row, quote


def _capture_binding(db, tenant, billing, expected):
    from hypermesh_service.payment_card_intent import _locked_attempt

    row, quote = _locked_quote(db, tenant, billing, expected["platform_id"])
    current = _locked_attempt(db, dict(tenant=tenant, billing=billing))
    tax = current["tax"] or {}
    frozen = (current["fee_policy"] or {}).get("subtotal_cents", tax.get("subtotal_cents"))
    if (not current["intent_id"] or current != expected or not row["user_id"]
            or current["context"] != quote or type(frozen) is not int
            or row["amount"] != frozen or tax.get("subtotal_cents") != frozen):
        raise HTTPException(409, "Card payment binding changed")
    return row


def capture_allowed(db: Connection, tenant: UUID, billing: UUID, expected: dict) -> bool:
    """Recheck after the provider read. Release locks before contacting the provider."""
    row = _capture_binding(db, tenant, billing, expected)
    now = db.scalar(text("SELECT extract(epoch FROM clock_timestamp())"))
    return (row["status"] == "pending" and not row["metadata"].get("pending_refund")
            and now < min(expected["deadline"], expected["tax"]["expires_at"]))


def record_cancellation(db: Connection, tenant: UUID, billing: UUID, expected: dict) -> bool:
    """Only a confirmed provider cancellation of the same pending attempt can fail the bill."""
    row = _capture_binding(db, tenant, billing, expected)
    if row["status"] != "pending":
        return False
    db.execute(text("""
        UPDATE billing_records SET status='failed'
        WHERE tenant_id=:tenant AND id=:billing
    """), dict(tenant=tenant, billing=billing))
    return True


def begin_attempt(db: Connection, tenant: UUID, billing: UUID, *, context: dict,
                  subtotal: int, address: dict, product: str, livemode: bool,
                  platform: str | None, deadline: int, fee_settings: dict,
                  transfers: bool) -> dict:
    """Caller validates the owner quote and provider settings before entry."""
    keys = dict(tenant=tenant, billing=billing)
    row, quote = _locked_quote(db, tenant, billing, platform)
    if (not row["user_id"] or row["status"] != "pending" or row["amount"] != subtotal
            or context != quote):
        raise HTTPException(409, "Lease payment quote changed")
    current = db.execute(text("""
        SELECT context,address,tax,product_id,livemode,platform_id,deadline,intent_id,fee_policy
        FROM payment_card_attempts WHERE tenant_id=:tenant AND billing_record_id=:billing FOR UPDATE
    """), keys).mappings().one_or_none()
    now = db.scalar(text("SELECT extract(epoch FROM clock_timestamp())"))
    if current is not None:
        policy = current["fee_policy"] or {}
        frozen = policy.get("subtotal_cents", (current["tax"] or {}).get("subtotal_cents"))
        if (frozen != subtotal or current["context"] != quote or current["address"] != address
                or current["livemode"] != livemode or current["platform_id"] != platform
                or not now < current["deadline"] <= deadline):
            raise HTTPException(409, "Frozen card attempt changed")
        return dict(current)
    if deadline <= now:
        raise HTTPException(409, "Lease payment quote expired")
    policy = fee_settings | card_mix(db, livemode=livemode, platform=platform)
    policy["subtotal_cents"] = subtotal
    attempt = db.execute(text("""
        INSERT INTO payment_card_attempts
            (tenant_id,billing_record_id,context,address,product_id,livemode,platform_id,deadline,fee_policy)
        VALUES (:tenant,:billing,CAST(:quote AS jsonb),CAST(:address AS jsonb),
                :product,:live,:platform,:deadline,CAST(:policy AS jsonb))
        RETURNING context,address,tax,product_id,livemode,platform_id,deadline,intent_id,fee_policy
    """), dict(keys, quote=json.dumps(quote), address=json.dumps(address), product=product,
               live=livemode, platform=platform, deadline=deadline, policy=json.dumps(policy))).mappings().one()
    db.execute(text("""
        UPDATE billing_records SET metadata=metadata || CAST(:setting AS jsonb)
        WHERE tenant_id=:tenant AND id=:billing
    """), dict(keys, setting=json.dumps({"connect_transfer_enabled": transfers})))
    return dict(attempt)


def record_capture_mode(db: Connection, tenant: UUID, billing: UUID, expected: dict,
                        *, intent_id: str, livemode: bool) -> None:
    """Record the verified charge mode on the caller's settlement transaction."""
    if (type(livemode) is not bool or expected["livemode"] is not livemode
            or expected["intent_id"] != intent_id):
        raise HTTPException(409, "Stripe capture binding differs")
    _capture_binding(db, tenant, billing, expected)
    recorded = db.scalar(text("""
        UPDATE billing_records SET stripe_livemode=:live
        WHERE tenant_id=:tenant AND id=:billing
          AND (stripe_livemode IS NULL OR stripe_livemode=:live)
        RETURNING stripe_livemode
    """), dict(tenant=tenant, billing=billing, live=livemode))
    if recorded is not livemode:
        raise HTTPException(409, "Stripe capture mode differs")
