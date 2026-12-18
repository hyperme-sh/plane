"""Tenant budget operations. Replays return the original balance after later burns."""
import json
from contextlib import contextmanager
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.outbox import enqueue
from controlplane_events.payloads.payment_events import BudgetAllocatedPayload
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import BUDGET
from hypermesh_service.private_data import database, payer_binding, result

router = APIRouter(prefix="/hypermesh/internal/payments/{tenant}/budgets")
readiness_router = APIRouter()


@readiness_router.get("/hypermesh/internal/payments/budgets/ready", status_code=204)
def readiness(request: Request):
    """Check the budget writer without touching tenant rows or publishing events."""
    engine = database(request, BUDGET)
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            ready = db.scalar(text("""
                SELECT NOT pg_is_in_recovery()
                    AND current_setting('transaction_read_only') = 'off'
                    AND has_table_privilege('users', 'SELECT')
                    AND has_table_privilege('crypto_agent_budgets', 'SELECT')
                    AND has_table_privilege('crypto_agent_budgets', 'INSERT')
                    AND has_table_privilege('crypto_agent_budgets', 'UPDATE')
                    AND has_table_privilege('payment_budget_operations', 'SELECT')
                    AND has_table_privilege('payment_budget_operations', 'INSERT')
                    AND has_table_privilege('service_outbox', 'INSERT')
            """))
    except SQLAlchemyError:
        raise HTTPException(503, "Budget persistence unavailable") from None
    if ready is not True:
        raise HTTPException(503, "Budget persistence unavailable")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


EVENT = "budget.allocated.v1"
MAX_AMOUNT = 2**63 - 1


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_pubkey: str
    mint_pubkey: str
    ceiling_lamports: int = Field(strict=True, ge=0, le=MAX_AMOUNT)
    label: str | None = Field(default=None, max_length=255)
    user_id: UUID | None = None

    @field_validator("owner_pubkey", "mint_pubkey")
    @classmethod
    def public_key(cls, value):
        if not 32 <= len(value) <= 44:
            raise ValueError("Invalid public identifier")
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        number = 0
        for char in value:
            number = number * 58 + alphabet.index(char)
        if len(value) - len(value.lstrip("1")) + (number.bit_length() + 7) // 8 != 32:
            raise ValueError("Invalid public identifier")
        return value


class Allocate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    delta_lamports: int = Field(strict=True, gt=0, le=MAX_AMOUNT)


@contextmanager
def transaction(request, tenant, *, read=False, snapshot=False):
    engine = database(request, BUDGET)
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            if read:
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            elif snapshot:
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Budget unavailable") from None


def view(row):
    return {key: str(row[key]) if key in ("id", "tenant_id") else row[key]
            for key in ("id", "tenant_id", "owner_pubkey", "mint_pubkey", "label",
                        "ceiling_lamports", "allocated_lamports")}


@router.get("")
def listing(tenant: UUID, request: Request, limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0, le=MAX_AMOUNT)):
    with transaction(request, tenant, read=True) as db:
        total = db.scalar(text("SELECT count(*) FROM crypto_agent_budgets WHERE tenant_id=:tenant"),
                          {"tenant": tenant})
        rows = db.execute(text("""
            SELECT * FROM crypto_agent_budgets WHERE tenant_id=:tenant
            ORDER BY created_at DESC, id LIMIT :limit OFFSET :offset
        """), {"tenant": tenant, "limit": limit, "offset": offset}).mappings().all()
    return result(items=[view(row) for row in rows], total=total, tenant_id=str(tenant))


@router.post("")
def create(tenant: UUID, body: Create, request: Request):
    with transaction(request, tenant, snapshot=True) as db:
        candidate = body.user_id
        linked = None
        if candidate is not None:
            if not candidate.int:
                raise HTTPException(422, "Invalid user ID")
            binding = payer_binding(db, tenant, str(candidate))
            if binding is not None and binding[0] == candidate:
                linked = candidate
        row = db.execute(text("""
            INSERT INTO crypto_agent_budgets
                (id,tenant_id,user_id,owner_pubkey,mint_pubkey,label,ceiling_lamports,allocated_lamports)
            VALUES (:id,:tenant,:user_id,
                    :owner_pubkey,:mint_pubkey,:label,:ceiling_lamports,0)
            RETURNING *
        """), dict(body.model_dump(), id=uuid4(), tenant=tenant, user_id=linked)).mappings().one()
    return result(**view(row))


def lookup(db, tenant, budget, *, lock=False):
    query = "SELECT * FROM crypto_agent_budgets WHERE tenant_id=:tenant AND id=:budget"
    row = db.execute(text(query + (" FOR UPDATE" if lock else "")),
                     {"tenant": tenant, "budget": budget}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Budget not found")
    return row


@router.get("/{budget}")
def get(tenant: UUID, budget: UUID, request: Request):
    with transaction(request, tenant, read=True) as db:
        row = lookup(db, tenant, budget)
    return result(**view(row))


def apply_allocation(db, tenant, budget, body):
    row = lookup(db, tenant, budget, lock=True)
    key = {"tenant": tenant, "budget": budget, "operation": body.operation_id}
    prior = db.execute(text("""
        SELECT delta, allocated_after, ceiling FROM payment_budget_operations
        WHERE tenant_id=:tenant AND budget_id=:budget AND operation_id=:operation
    """), key).mappings().one_or_none()
    delta = body.delta_lamports
    if prior is not None:
        if prior["delta"] != delta:
            raise HTTPException(409, "Allocation operation reused with a different delta")
        return dict(view(row), allocated_lamports=prior["allocated_after"], ceiling_lamports=prior["ceiling"])
    balance = row["allocated_lamports"] + delta
    ceiling = row["ceiling_lamports"]
    if balance > ceiling:
        raise HTTPException(409, "Insufficient budget headroom")
    params = dict(key, delta=delta, balance=balance, ceiling=ceiling)
    db.execute(text("""
        UPDATE crypto_agent_budgets SET allocated_lamports=:balance, updated_at=now()
        WHERE tenant_id=:tenant AND id=:budget RETURNING id
    """), params).scalar_one()
    db.execute(text("""
        INSERT INTO payment_budget_operations
        (tenant_id,budget_id,operation_id,delta,allocated_after,ceiling)
        VALUES (:tenant,:budget,:operation,:delta,:balance,:ceiling)
    """), params)
    business = f"{budget}:{body.operation_id}"
    identifier = uuid5(NAMESPACE_URL, f"payment-service:{tenant}:{business}:{EVENT}")
    payload = BudgetAllocatedPayload(tenant_id=tenant, budget_id=budget, user_id=row["user_id"],
                                     delta_lamports=delta, allocated_after=balance, ceiling_lamports=ceiling)
    envelope = ControlPlaneEventEnvelope(service="payment-service", tenant_id=tenant,
        event_type=EVENT, correlation_id=business, payload=payload.to_envelope_payload())
    enqueue(db, envelope, event_id=identifier)
    return dict(view(row), allocated_lamports=balance)


@router.post("/{budget}/allocate")
def allocate(tenant: UUID, budget: UUID, body: Allocate, request: Request):
    with transaction(request, tenant) as db:
        projection = apply_allocation(db, tenant, budget, body)
    return result(**projection, operation_id=str(body.operation_id))


def _atoms(value):
    if type(value) is not int or not 0 <= value <= MAX_AMOUNT:
        raise HTTPException(409, "Invalid stored settlement amount")
    return value


def _burn_target(db, tenant, user, metadata):
    budget = metadata.get("fake_usdc_budget_id")
    if budget is not None:
        try:
            identifier = UUID(str(budget))
        except ValueError:
            raise HTTPException(409, "Invalid settlement budget") from None
        row = lookup(db, tenant, identifier, lock=True)
        if row["user_id"] is not None and row["user_id"] != user:
            raise HTTPException(409, "Settlement budget owner mismatch")
        return identifier
    if user is None:
        return None
    matches = db.execute(text("""
        SELECT id FROM crypto_agent_budgets
        WHERE tenant_id=:tenant AND user_id=:user AND label='fake-usdc'
        ORDER BY id LIMIT 2 FOR UPDATE
    """), {"tenant": tenant, "user": user}).scalars().all()
    if len(matches) > 1:
        raise HTTPException(409, "Ambiguous settlement budget")
    return matches[0] if matches else None


def burn_settlement(db, tenant, billing):
    key = {"tenant": tenant, "billing": billing}
    row = db.execute(text("""
        SELECT user_id, metadata FROM billing_records
        WHERE tenant_id=:tenant AND id=:billing AND scope='lease' AND payment_type='usdc'
        FOR UPDATE
    """), key).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Lease payment not found")
    meta = row["metadata"]
    if not isinstance(meta, dict):
        raise HTTPException(409, "Invalid settlement")
    if meta.get("ledger_side_effects_done") is True or meta.get("side_effects_done") is True:
        return 0
    plan = meta.get("settle_side_effects")
    if (not isinstance(plan, dict) or meta.get("side_effects_done") is not False
            or not (meta.get("failure_settled") is True or meta.get("stripe_refund_id")
                    or meta.get("refunded_remainder_cents") is not None)):
        raise HTTPException(409, "No committed settlement")
    live = _atoms(meta.get("usdc_ledger_live_atoms", meta.get("usdc_unit_map_atoms", 0)))
    keep = min(live, _atoms(plan.get("keep_atoms")))
    burned = live - keep
    patch = dict(usdc_kind="ledger_unit", usdc_withdrawable=False, usdc_chain=False,
                 renter_wallet_credited=False, usdc_ledger_live_atoms=keep,
                 usdc_ledger_burned_atoms=burned, usdc_ledger_burned=keep == 0 or burned > 0,
                 ledger_side_effects_done=True)
    if plan.get("refund_cents") is not None:
        patch["refunded_remainder_cents"] = _atoms(plan["refund_cents"])
    if burned:
        budget = _burn_target(db, tenant, row["user_id"], meta)
        if budget is not None:
            db.execute(text("""
                UPDATE crypto_agent_budgets
                SET allocated_lamports=greatest(0, allocated_lamports-:burned), updated_at=now()
                WHERE tenant_id=:tenant AND id=:budget
            """), {"tenant": tenant, "budget": budget, "burned": burned})
    db.execute(text("""
        UPDATE billing_records SET metadata=metadata || CAST(:patch AS jsonb), updated_at=now()
        WHERE tenant_id=:tenant AND id=:billing
    """), {**key, "patch": json.dumps(patch)})
    return burned


@router.post("/settlements/{billing}/burn")
def burn(tenant: UUID, billing: UUID, request: Request):
    with transaction(request, tenant) as db:
        burned = burn_settlement(db, tenant, billing)
    return result(tenant_id=str(tenant), billing_id=str(billing), burned_atoms=burned)
