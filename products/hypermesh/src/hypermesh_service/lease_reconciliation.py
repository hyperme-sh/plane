"""Owner reads and durable intent recovery; event delivery is only a wake-up."""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
import uuid
from fastapi import HTTPException
from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.lease_transactions import (
    commit_decision,
    refresh_lease,
    recovery_candidates,
    has_start_job,
)

logger = logging.getLogger(__name__)
INTENT_TIMEOUT = timedelta(minutes=5)


def validate_payment(answer, lease):
    if answer is None:
        return None
    if (
        answer.get("tenant_id") != str(lease.tenant_id)
        or answer.get("lease_id") != str(lease.id)
        or (
            lease.billing_record_id is not None
            and answer.get("billing_record_id") != str(lease.billing_record_id)
        )
        or (
            lease.creation_intent
            and answer.get("actor_sub") is not None
            and answer["actor_sub"]
            != lease.creation_intent.get("actor_sub", str(lease.renter_user_id))
        )
    ):
        raise HTTPException(409, "Payment owner binding differs")
    if (
        type(answer.get("amount_cents")) is not int
        or answer["amount_cents"] < 0
        or answer.get("currency") not in {"usd", "usdc"}
    ):
        raise HTTPException(502, "Invalid payment owner amount or currency")
    if lease.payment_currency == "usd" and lease.status is LeaseStatus.OFFERED:
        intent = lease.creation_intent or {}
        if (
            answer.get("currency") != "usd"
            or answer.get("amount_cents") != intent.get("amount_cents")
            or answer.get("actor_sub") != intent.get("actor_sub")
        ):
            raise HTTPException(409, "USD payment differs from committed lease quote")
    uuid.UUID(answer["billing_record_id"])
    return answer


async def owner_payment(payment, lease):
    if payment is None or not hasattr(payment, "read_lease_payment"):
        raise HTTPException(503, "Payment owner lookup is unavailable")
    return validate_payment(
        await payment.read_lease_payment(tenant_id=lease.tenant_id, lease_id=lease.id),
        lease,
    )


PROVIDER_FAILURE_CODES = frozenset({"funding_failed", "tax_failed", "payout_failed", "refund_failed"})


def receive_provider_failures(store, lease, answer):
    """Accept only reports read from the provider for this exact lease and payment."""
    reports = (answer or {}).get("provider_failures", [])
    if not isinstance(reports, list) or any(not isinstance(code, str) or code not in PROVIDER_FAILURE_CODES for code in reports):
        raise HTTPException(502, "Invalid payment provider failure report")
    if not reports:
        return lease
    if lease.billing_record_id is None or answer["billing_record_id"] != str(lease.billing_record_id):
        raise HTTPException(409, "Payment provider report has no matching contract binding")
    if answer.get("currency") != lease.payment_currency:
        raise HTTPException(409, "Provider failure currency differs from the contract")
    intent = lease.creation_intent or {}
    recorded = set(intent.get("provider_failures", []))
    new = set(reports) - recorded
    if not new:
        return lease
    next_intent = dict(intent, provider_failures=sorted(recorded | new))
    # Pre-intent leases already exist and have no creation operation to resume.
    next_intent.setdefault("state", "confirmed")
    updates = {"creation_intent": next_intent}
    if "funding_failed" in new:
        if answer.get("status") != "failed":
            raise HTTPException(409, "Funding failure requires a terminal provider result")
        if lease.status is LeaseStatus.OFFERED and lease.activated_at is None:
            next_intent["state"] = "funding_declined"
            updates["status"] = LeaseStatus.FAILED
            updates["ended_at"] = datetime.now(UTC)
    updated = commit_decision(store, lease,
        expected={"status": lease.status, "creation_intent": lease.creation_intent,
                  "billing_record_id": lease.billing_record_id},
        updates=updates, operation="provider-failure:" + ",".join(next_intent["provider_failures"]),
        reason="provider_" + ",".join(sorted(new)))
    if updated is None:
        raise HTTPException(409, "Contract changed during provider reconciliation")
    return updated


async def finish_refund(store, lease, payment):
    pending = lease.refund_pending
    if not pending or pending.get("state") == "acknowledged":
        return lease
    if payment is None:
        raise HTTPException(503, "Payment owner is unavailable")
    await payment.uncharge_undelivered(
        tenant_id=lease.tenant_id,
        billing_record_id=lease.billing_record_id,
        delivered_cents=0,
        reserved_cents=pending["amount_cents"],
        failed_at=datetime.fromisoformat(pending["failed_at"]),
        idempotency_key=pending["key"],
    )
    final = LeaseStatus(pending["final_status"])
    updated = commit_decision(
        store,
        lease,
        expected={"status": lease.status, "refund_pending": pending},
        updates={
            "status": final,
            "refund_pending": pending | {"state": "acknowledged"},
            "gross_cents": 0,
            "ended_at": (
                datetime.fromisoformat(pending["failed_at"])
                if final is LeaseStatus.REFUNDED
                else lease.ended_at
            ),
        },
        operation="refund-ack:" + pending["key"],
        reason=pending["reason"],
        emit=final is LeaseStatus.REFUNDED,
    )
    return updated or store.leases_for(lease.tenant_id).get(lease.id) or lease


async def request_refund(
    store, lease, payment, reason, *, final_status=LeaseStatus.REFUNDED
):
    if lease.refund_pending:
        return await finish_refund(store, lease, payment)
    if lease.billing_record_id is None:
        return (
            commit_decision(
                store,
                lease,
                expected={"status": lease.status},
                updates={
                    "status": final_status,
                    "ended_at": datetime.now(UTC),
                    "gross_cents": 0,
                },
                operation="unfunded-close",
                reason=reason,
                emit=final_status is LeaseStatus.REFUNDED,
            )
            or lease
        )
    answer = await owner_payment(payment, lease)
    if answer is None:
        raise HTTPException(503, "Payment owner has no matching payment")
    amount = answer["amount_cents"]
    pending = {
        "key": f"lease-settle-{lease.billing_record_id}-{amount}",
        "amount_cents": amount,
        "failed_at": datetime.now(UTC).isoformat(),
        "reason": reason,
        "final_status": str(final_status),
    }
    decided = commit_decision(
        store,
        lease,
        expected={"status": lease.status, "refund_pending": None},
        updates={
            "status": (
                LeaseStatus.FAILED
                if final_status is LeaseStatus.FAILED
                else LeaseStatus.SUSPENDED
            ),
            "refund_pending": pending,
            "gross_cents": amount,
            "payment_currency": answer["currency"],
        },
        operation="refund-decision:" + pending["key"],
        reason=reason,
    )
    return (
        await finish_refund(store, decided, payment)
        if decided
        else store.leases_for(lease.tenant_id)[lease.id]
    )


async def resume_intent(
    store, lease, payment, contract, *, authorization=None, now=None
):
    from hypermesh_service.leases import _fund_neutral_offer, retry_self_use_start
    from hypermesh_service.shared_capacity import reserve_for_intent

    now = now or datetime.now(UTC)
    async with store.payment_callback_lock(lease.tenant_id, lease.id) as acquired:
        if not acquired:
            raise HTTPException(409, "Lease intent is being reconciled")
        lease = refresh_lease(store, lease.tenant_id, lease.id)
        if lease is None:
            raise HTTPException(404, "Lease intent no longer exists")
        intent = lease.creation_intent
        if not intent or intent["state"] in {"confirmed", "funding_declined"}:
            return lease
        # Some persisted pre-start declines used the generic aborted state.
        if (intent["state"] == "aborted" and lease.status is LeaseStatus.FAILED
                and lease.activated_at is None and "funding_failed" in intent.get("provider_failures", [])):
            return lease
        if intent["state"] == "pending" and lease.status is LeaseStatus.OFFERED:
            try:
                await reserve_for_intent(store, lease)
            except HTTPException as error:
                if error.status_code == 409:
                    commit_decision(
                        store, lease,
                        expected={"status": LeaseStatus.OFFERED, "creation_intent": intent},
                        updates={"status": LeaseStatus.FAILED, "creation_intent": intent | {"state": "aborted"}},
                        operation="shared-capacity-denied", reason="shared_host_reserved",
                    )
                raise
        answer = None
        paid_path = not lease.self_use and lease.accounting_backend is None
        if paid_path:
            answer = await owner_payment(payment, lease)
            if (
                answer is None
                and authorization is not None
                and intent["state"] == "pending"
                and lease.status is LeaseStatus.OFFERED
                and now < lease.created_at + INTENT_TIMEOUT
            ):
                await payment.create_lease_payment(
                    tenant_id=lease.tenant_id,
                    authorization=authorization,
                    amount_cents=intent["amount_cents"],
                    metadata=intent["metadata"],
                )
                answer = await owner_payment(payment, lease)
            if answer is None:
                if intent["state"] == "aborted":
                    return lease
                if now >= lease.created_at + INTENT_TIMEOUT:
                    return (
                        commit_decision(
                            store,
                            lease,
                            expected={"creation_intent": intent},
                            updates={
                                "status": (
                                    lease.status
                                    if lease.status
                                    in {LeaseStatus.REFUNDED, LeaseStatus.ENDED}
                                    else LeaseStatus.FAILED
                                ),
                                "creation_intent": intent | {"state": "aborted"},
                            },
                            operation="intent-aborted",
                            reason="checkout_expired",
                        )
                        or lease
                    )
                return lease
        if intent["state"] == "aborted" or lease.status in {
            LeaseStatus.FAILED,
            LeaseStatus.REFUNDED,
            LeaseStatus.ENDED,
        }:
            if answer is None:
                return lease
            bound = lease
            if lease.billing_record_id is None:
                bound = commit_decision(
                    store,
                    lease,
                    expected={
                        "creation_intent": intent,
                        "billing_record_id": lease.billing_record_id,
                    },
                    updates={
                        "billing_record_id": uuid.UUID(answer["billing_record_id"]),
                        "gross_cents": answer["amount_cents"],
                        "payment_currency": answer["currency"],
                    },
                    operation="late-payment-binding",
                )
            return await request_refund(
                store, bound or lease, payment, "checkout_expired"
            )
        try:
            contract_id = await contract.fulfill(
                tenant_id=lease.tenant_id,
                lease_id=lease.id,
                reserved_hours=lease.reserved_hours,
                renter_subject=str(lease.renter_user_id),
                host_subject=str(lease.device_id),
                contract_id=(
                    uuid.UUID(intent["contract_id"])
                    if intent.get("contract_id")
                    else None
                ),
                meters=intent["meters"],
            )
            expiry = contract.take_acknowledged_until(contract_id)
            if expiry is None or expiry.tzinfo is None or expiry <= now:
                raise HTTPException(503, "Owner contract expiry was not acknowledged")
        except Exception:
            if answer is None and now >= lease.created_at + INTENT_TIMEOUT:
                return (
                    commit_decision(
                        store,
                        lease,
                        expected={"creation_intent": intent},
                        updates={
                            "status": LeaseStatus.FAILED,
                            "creation_intent": intent | {"state": "aborted"},
                        },
                        operation="intent-aborted",
                        reason="contract_unavailable",
                    )
                    or lease
                )
            if answer is not None and now >= lease.created_at + INTENT_TIMEOUT:
                bound = commit_decision(
                    store,
                    lease,
                    expected={"creation_intent": intent},
                    updates={
                        "billing_record_id": uuid.UUID(answer["billing_record_id"]),
                        "creation_intent": intent | {"state": "aborted"},
                    },
                    operation="intent-contract-timeout",
                )
                if bound:
                    return await request_refund(
                        store, bound, payment, "contract_unavailable"
                    )
            raise
        changes = {
            "gross_cents": 0,
            "payment_amount_atoms": 0,
            "contract_id": contract_id,
            "contract_until": expiry,
            "creation_intent": intent | {"state": "confirmed"},
            "status": LeaseStatus.PAID if lease.self_use else LeaseStatus.OFFERED,
        }
        if answer is not None:
            changes.update(
                billing_record_id=uuid.UUID(answer["billing_record_id"]),
                gross_cents=answer["amount_cents"],
                payment_test_credit_available=answer.get("test_credit_available")
                is True,
                payment_currency=answer["currency"],
                payment_amount_atoms=(
                    answer["amount_cents"] * 10000
                    if answer["currency"] == "usdc"
                    else 0
                ),
            )
        confirmed = commit_decision(
            store,
            lease,
            expected={"status": LeaseStatus.OFFERED, "creation_intent": intent},
            updates=changes,
            operation="intent-confirmed",
            host_free=True,
        )
        if confirmed is None:
            if answer is not None:
                bound = commit_decision(
                    store,
                    lease,
                    expected={"creation_intent": intent},
                    updates={
                        "billing_record_id": uuid.UUID(answer["billing_record_id"]),
                        "creation_intent": intent | {"state": "aborted"},
                    },
                    operation="intent-host-lost",
                )
                if bound:
                    await request_refund(store, bound, payment, "host_unavailable")
            raise HTTPException(409, "Host reservation was lost")
    if confirmed.accounting_backend is not None:
        return await _fund_neutral_offer(store, confirmed, payment)
    return (
        await retry_self_use_start(store, confirmed)
        if confirmed.self_use
        else confirmed
    )


async def reconcile_payment(store, lease, payment, *, now=None):
    from hypermesh_service.leases import _start_authorized_lease

    if lease.refund_pending:
        return await finish_refund(store, lease, payment)
    if lease.status not in {
        LeaseStatus.OFFERED,
        LeaseStatus.PAID,
        LeaseStatus.SUSPENDED,
    }:
        return lease
    if lease.self_use or lease.accounting_backend is not None:
        return lease
    answer = await owner_payment(payment, lease)
    lease = receive_provider_failures(store, lease, answer)
    if lease.status is LeaseStatus.FAILED:
        return lease
    if lease.status is LeaseStatus.OFFERED and lease.payment_currency == "usd":
        from hypermesh_service.lease_checkout import checkout_expired

        # Older payment owners omit paid_at. Before expiry their authenticated
        # status suffices; after expiry payment timing must be authoritative.
        paid = answer is not None and answer["status"] == "succeeded"
        paid_at = answer.get("paid_at") if paid else None
        if paid_at is not None:
            try:
                paid_at = datetime.fromisoformat(paid_at)
                if paid_at.tzinfo is None:
                    raise ValueError("Payment timestamp requires a timezone")
            except (ValueError, TypeError):
                raise HTTPException(502, "Invalid payment owner timestamp") from None
        if paid and paid_at is None and checkout_expired(lease, now):
            raise HTTPException(
                503, "Payment owner timestamp required after Checkout expiry"
            )
        late = paid_at is not None and checkout_expired(lease, paid_at)
        if late or (not paid and checkout_expired(lease, now)):
            expired = commit_decision(
                store,
                lease,
                expected={
                    "status": LeaseStatus.OFFERED,
                    "creation_intent": lease.creation_intent,
                },
                updates={
                    "status": LeaseStatus.FAILED,
                    "creation_intent": dict(lease.creation_intent or {})
                    | {"state": "aborted"},
                },
                operation="checkout-expired",
                reason="checkout_expired",
            )
            if expired is None:
                return store.leases_for(lease.tenant_id).get(lease.id)
            return await request_refund(
                store,
                expired,
                payment,
                "checkout_expired",
                final_status=LeaseStatus.FAILED,
            )
    if answer is None or answer["status"] != "succeeded":
        return lease
    if lease.creation_intent and lease.creation_intent["state"] != "confirmed":
        return lease
    if lease.status is LeaseStatus.SUSPENDED:
        if lease.activated_at is None and lease.close_requested_at is None:
            return await request_refund(
                store,
                lease,
                payment,
                "suspended_before_start",
                final_status=LeaseStatus.SUSPENDED,
            )
        return lease
    paid = lease
    if lease.status is LeaseStatus.OFFERED:
        paid = commit_decision(
            store,
            lease,
            expected={
                "status": LeaseStatus.OFFERED,
                "billing_record_id": lease.billing_record_id,
            },
            updates={
                "status": LeaseStatus.PAID,
                "billing_record_id": uuid.UUID(answer["billing_record_id"]),
                "gross_cents": answer["amount_cents"],
                "payment_currency": answer["currency"],
            },
            operation="owner-paid:" + answer["billing_record_id"],
            host_free=True,
        )
    if paid is None:
        current = store.leases_for(lease.tenant_id).get(lease.id)
        if current is not None and current.status is LeaseStatus.OFFERED:
            return await request_refund(store, current, payment, "host_unavailable")
        return current
    return await _start_authorized_lease(store, paid, payment)


async def refresh_participants(store):
    from hypermesh_service.shared_capacity import SharedCapacity

    capacity = getattr(store, "shared_capacity", None)
    if isinstance(capacity, SharedCapacity) and capacity.database_source:
        try:
            await asyncio.to_thread(capacity.refresh_devices)
        except HTTPException:
            logger.warning("Shared capacity participant refresh unavailable")
            return capacity.participants_loaded
    return True


async def sweep_once(store, payment, contract, *, blocked=lambda: False, now=None):
    from hypermesh_service.leases import (
        _enqueue_lease_start,
        _fund_neutral_offer,
        retry_self_use_start,
    )

    from hypermesh_service.owner_host_retirement import retire_drained_hosts

    from hypermesh_service import startup_delegation
    if not blocked() and not await refresh_participants(store):
        return
    if not blocked():
        try:
            await startup_delegation.reconcile(store)
        except Exception:
            logger.warning("TEST delegation sweep unavailable")
    for tenant in store.known_tenant_ids():
        if blocked():
            return
        try:
            await retire_drained_hosts(store, tenant)
        except Exception:
            logger.exception("Could not check for drained owner hosts")
        authority = store.shared_capacity
        if authority is not None:
            try:
                await authority.reconcile(store, tenant)
            except Exception:
                logger.warning("Shared host capacity remains reserved after owner reconciliation failed")
            try:
                await authority.reconcile_certifications(store, tenant)
            except Exception:
                logger.warning("Shared certification capacity remains reserved after owner reconciliation failed")
        for lease in recovery_candidates(store, tenant):
            if lease.ruleset_version == startup_delegation.RULE:
                continue
            if blocked():
                return
            try:
                if (
                    lease.creation_intent
                    and lease.creation_intent["state"] != "confirmed"
                    and not lease.refund_pending
                ):
                    authority = contract
                    if lease.self_use:
                        from hypermesh_service.self_use_contract import (
                            configured_authority,
                        )

                        authority = configured_authority() or contract
                    lease = await resume_intent(
                        store, lease, payment, authority, now=now
                    )
                if lease.self_use and lease.status in {
                    LeaseStatus.PAID,
                    LeaseStatus.STARTING,
                }:
                    await retry_self_use_start(store, lease)
                    continue
                if (
                    lease.accounting_backend
                    and lease.status in {LeaseStatus.OFFERED, LeaseStatus.PAID}
                    and lease.contract_id
                ):
                    await _fund_neutral_offer(store, lease, payment)
                    continue
                async with store.payment_callback_lock(tenant, lease.id) as acquired:
                    if not acquired:
                        continue
                    lease = refresh_lease(store, tenant, lease.id)
                    if lease is None:
                        continue
                    lease = await reconcile_payment(store, lease, payment, now=now)
                    if (
                        lease is not None
                        and lease.status is LeaseStatus.STARTING
                        and not has_start_job(store, lease)
                    ):
                        _enqueue_lease_start(store, lease)
            except Exception:
                logger.warning("Lease reconciliation remains pending for %s", lease.id)


async def run_reconciliation(store, payment, contract, stop, *, blocked=lambda: False):
    while not stop.is_set():
        try:
            await sweep_once(store, payment, contract, blocked=blocked)
        except Exception:
            logger.warning("Lease owner scan unavailable; retrying on next interval")
        try:
            await asyncio.wait_for(stop.wait(), timeout=15)
        except TimeoutError:
            pass
