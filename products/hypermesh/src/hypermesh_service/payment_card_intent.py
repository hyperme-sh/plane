"""Bind a validated provider result inside the caller's authorized billing transaction."""
from collections.abc import Mapping
import json
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError


def _locked_attempt(db: Connection, params: dict):
    current = db.execute(text("""
        SELECT context, address, tax, product_id, livemode, platform_id, deadline, intent_id, fee_policy
        FROM payment_card_attempts
        WHERE tenant_id=:tenant AND billing_record_id=:billing FOR UPDATE
    """), params).mappings().one_or_none()
    if current is None:
        raise HTTPException(404, "Card attempt not found")
    return current


def freeze_tax(db: Connection, tenant: UUID, billing: UUID, expected: Mapping,
               tax: dict) -> dict:
    """Store validated tax on the caller's locked pending quote. Return the latest attempt."""
    params = {"tenant": tenant, "billing": billing}
    current = _locked_attempt(db, params)
    if (not tax or expected["tax"] is not None or expected["intent_id"] is not None
            or dict(current, tax=None, intent_id=None) != expected):
        raise HTTPException(409, "Frozen card attempt changed")
    if current["tax"] == tax:
        # Another request may already have created an intent for this calculation.
        return dict(current)
    if current["tax"] is not None or current["intent_id"] is not None:
        raise HTTPException(409, "Frozen Stripe Tax calculation differs")
    db.execute(text("""
        UPDATE payment_card_attempts SET tax=CAST(:tax AS jsonb)
        WHERE tenant_id=:tenant AND billing_record_id=:billing
    """), dict(params, tax=json.dumps(tax)))
    return dict(current, tax=tax)


def bind_intent(db: Connection, tenant: UUID, billing: UUID,
                expected: Mapping, intent_id: str) -> bool:
    """Return whether this call first bound the intent. The caller sets tenant scope."""
    if not isinstance(intent_id, str) or not re.fullmatch(r"pi_[A-Za-z0-9]+", intent_id):
        raise HTTPException(422, "Invalid payment intent ID")
    params = {"tenant": tenant, "billing": billing, "intent": intent_id}
    current = _locked_attempt(db, params)
    if current["tax"] is None or expected.get("intent_id") not in (None, intent_id):
        raise HTTPException(409, "Frozen card attempt changed")
    if current["intent_id"] == intent_id and current == dict(expected, intent_id=intent_id):
        return False
    if current["intent_id"] is not None or current != expected:
        raise HTTPException(409, "Frozen card attempt changed")
    try:
        db.execute(text("""
            UPDATE payment_card_attempts SET intent_id=:intent
            WHERE tenant_id=:tenant AND billing_record_id=:billing
        """), params)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(409, "Payment intent already bound") from None
    return True
