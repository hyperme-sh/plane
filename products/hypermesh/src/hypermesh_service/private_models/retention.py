"""Model retention deadlines derived from persisted renter execution."""
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import String, cast, func, or_, select, text

from hypermesh_service.models import HypermeshLease, HypermeshModelOwnerClosure, HypermeshModelValidation
from hypermesh_service.persist import PROVISIONAL_CLAIM_SECONDS

INACTIVITY_PERIOD = timedelta(days=365)
NOTICE_PERIOD = timedelta(days=30)
ACCOUNT_CLOSURE_PERIOD = timedelta(days=90)
COMMITTED = ("paid", "starting", "active", "suspended")


def scope_ids(tenant, revision):
    return select(cast(HypermeshModelValidation.id, String)).where(
        HypermeshModelValidation.tenant_id == tenant,
        HypermeshModelValidation.revision_id == revision,
    )


def lease_scope(tenant, revision):
    return (
        HypermeshLease.tenant_id == tenant,
        HypermeshLease.private_model["validation_id"].astext.in_(scope_ids(tenant, revision)),
    )


async def commitment(session, tenant, revision, now, *, lock=True):
    # Only reconciliation locks leases; read-only reporting must not compete
    # with its revision/lease lock order.
    query = select(HypermeshLease.id).where(
        *lease_scope(tenant, revision), HypermeshLease.status.in_(COMMITTED),
    ).limit(1)
    live = await session.scalar(query.with_for_update() if lock else query)
    if live is not None:
        return live
    query = select(HypermeshLease).where(
        *lease_scope(tenant, revision), HypermeshLease.status == "offered",
        or_(HypermeshLease.billing_record_id.is_not(None),
            HypermeshLease.created_at > now - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)),
    )
    offers = await session.scalars(query.with_for_update() if lock else query)
    from hypermesh_service.lease_checkout import checkout_deadline
    for offer in offers:
        # A billing-bound offer uses the checkout owner's frozen expiry, not
        # the much shorter reservation for an unbound provisional claim.
        if offer.billing_record_id is None or now < checkout_deadline(offer):
            return offer.id
    return None


async def last_use(session, tenant, row, now):
    # Failed/unpaid offers and simply viewing or validating a model are not use.
    latest = await session.scalar(select(func.max(func.greatest(
        HypermeshLease.activated_at, HypermeshLease.ended_at, HypermeshLease.failed_at,
    ))).where(*lease_scope(tenant, row.id), HypermeshLease.activated_at.is_not(None)))
    running = await session.scalar(select(HypermeshLease.id).where(
        *lease_scope(tenant, row.id), HypermeshLease.status.in_(("active", "suspended")),
    ).limit(1))
    anchor = max(stamp for stamp in (row.sealed_at or row.created_at,
                                    row.inactivity_anchor_at, latest) if stamp is not None)
    return max(anchor, now) if running is not None else anchor


def deadlines(row, anchor, closure=None):
    inactive = anchor + INACTIVITY_PERIOD
    closed = closure.closed_at + ACCOUNT_CLOSURE_PERIOD if closure else None
    return inactive, min(inactive, closed) if closed is not None else inactive


def record_clock(row, anchor, now):
    deadline, _ = deadlines(row, anchor)
    if row.inactivity_anchor_at != anchor:
        row.inactivity_notice_at = None
    row.inactivity_anchor_at = anchor
    row.inactivity_delete_after = deadline
    if now >= deadline - NOTICE_PERIOD and row.inactivity_notice_at is None:
        # Durable owner-visible notice, not a claim that an email was sent.
        row.inactivity_notice_at = now
    return deadline


async def require_new_use(session, tenant, row):
    # Serialize new work with closure recording, including an absent closure row.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"private-model-upload:{tenant}"})
    if await session.get(HypermeshModelOwnerClosure, (tenant, row.owner_sub)) is not None:
        raise HTTPException(409, "Model owner account is closed")
    now = datetime.now(UTC)
    anchor = await last_use(session, tenant, row, now)
    if now >= anchor + INACTIVITY_PERIOD:
        raise HTTPException(409, "Private model retention deadline reached")
