"""Payment reads committed lease state through a dedicated owner credential."""

from datetime import datetime, timezone
import hmac
import os
from pathlib import Path
import uuid
from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from hypermesh_service.lease_outcomes import outcome_from_row
from hypermesh_service.persist import OWNER_TENANT_SQL

router = APIRouter()


def read_outcomes(persist, tenant, billing, *, readiness=None):
    with persist.session_factory() as session:
        session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant)})
        rows = (
            session.execute(
                text(
                    """SELECT row_to_json(l) AS lease,
            d.usdc_pubkey AS wallet, COALESCE(l.host_org_id,d.host_org_id) AS host_org
            FROM hypermesh_leases l LEFT JOIN hypermesh_devices d
              ON d.tenant_id=l.tenant_id AND d.id=l.device_id
            WHERE l.tenant_id=:tenant AND l.billing_record_id=:billing LIMIT 2"""
                ),
                {"tenant": tenant, "billing": billing},
            )
            .mappings()
            .all()
        )
    if len(rows) > 1:
        raise HTTPException(409, "Payment is bound to multiple leases")
    if not rows:
        raise HTTPException(404, "Payment lease not found")
    row = rows[0]
    lease = row["lease"]
    results = []
    # A terminal lease still exposes its committed start, so delayed triggers
    # and the sweep see the same ordered facts without consulting an event log.
    if lease.get("activated_at"):
        started = dict(row, lease=dict(lease, status="active"))
        result = outcome_from_row(started, tenant, lease["id"])
        if result:
            results.append(result)
    if lease["status"] != "active":
        result = outcome_from_row(row, tenant, lease["id"])
        if result:
            results.append(result)
    return {
        "tenant_id": str(tenant),
        "billing_record_id": str(billing),
        "lease_id": str(lease["id"]),
        "status": lease["status"],
        "checkout": checkout_quote(lease, readiness),
        "outcomes": [
            {"event_id": str(eid), "envelope": event.model_dump(mode="json")}
            for eid, event in results
        ],
    }


def checkout_quote(lease, readiness):
    intent = lease.get("creation_intent") or {}
    amount = intent.get("amount_cents")
    buyer_use = (intent.get("metadata") or {}).get("buyer_use")
    try:
        deadline = datetime.fromisoformat(lease.get("contract_until") or "")
        if intent.get("checkout_expires_at"):
            deadline = min(
                deadline, datetime.fromisoformat(intent["checkout_expires_at"])
            )
        current_contract = bool(lease.get("contract_id")) and deadline > datetime.now(
            timezone.utc
        )
    except (TypeError, ValueError):
        current_contract = False
    valid = (
        current_contract
        and lease.get("status") == "offered"
        and not lease.get("activated_at")
        and not lease.get("refund_pending")
        and intent.get("state") == "confirmed"
        and lease.get("payment_currency") == "usd"
        and type(amount) is int
        and amount > 0
        and bool(lease.get("renter_organization_id"))
        and bool(intent.get("actor_sub"))
        and buyer_use in (None, "business", "personal")
    )
    quote = {
        "amount_cents": amount,
        "currency": lease.get("payment_currency"),
        "user_id": str(lease.get("renter_user_id")),
        "organization_id": str(lease.get("renter_organization_id")),
        "actor_sub": intent.get("actor_sub"),
        "start_ready": bool(valid and readiness and readiness(lease) is True),
    }
    if buyer_use in ("business", "personal"):
        quote["buyer_use"] = buyer_use
        if current_contract:
            quote["expires_at"] = int(deadline.timestamp())
    return quote


def require_payment_read(request: Request) -> uuid.UUID:
    expected = os.environ.get("PLANE_PAYMENT_READ_TOKEN", "")
    token_file = os.environ.get("PLANE_PAYMENT_READ_TOKEN_FILE", "")
    if token_file:
        if expected:
            raise HTTPException(503, "Configure one payment read token source")
        expected = Path(token_file).read_text().strip()
    guard_credential(expected, "PLANE_PAYMENT_READ_TOKEN")
    supplied = request.headers.get("authorization", "")
    if not expected or expected != expected.strip():
        raise HTTPException(503, "Payment read authentication is not configured")
    if not hmac.compare_digest(supplied.encode(), ("Bearer " + expected).encode()):
        raise HTTPException(401, "Payment read credential required")
    try:
        return uuid.UUID(request.headers.get("X-Tenant-ID", ""))
    except ValueError:
        raise HTTPException(400, "Tenant identity required") from None


@router.get(
    "/hypermesh/internal/payments/{billing_id}/outcomes", include_in_schema=False
)
def payment_outcomes(request: Request, billing_id: uuid.UUID):
    tenant = require_payment_read(request)
    persist = request.app.state.hm_persist
    if not callable(getattr(persist, "session_factory", None)):
        raise HTTPException(503, "Committed owner storage unavailable")

    def readiness(lease):
        from types import SimpleNamespace
        from hypermesh_service.billing_api import start_ready

        store = getattr(request.app.state, "hm_store", None)
        if store is None:
            return False
        store.reload_billing_state(tenant)
        return start_ready(
            request,
            tenant,
            SimpleNamespace(
                lease_id=uuid.UUID(lease["id"]),
                lease_status=lease["status"],
                activated_at=lease.get("activated_at"),
            ),
        )

    return read_outcomes(persist, tenant, billing_id, readiness=readiness)
