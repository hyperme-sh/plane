"""Compare-and-set lease decisions, audit, and outbox in one Plane transaction."""

from copy import deepcopy
from datetime import UTC, datetime
import uuid
from sqlalchemy import and_, or_, func, select, text, null
from hypermesh_service.domain.models import placement_blocked
from hypermesh_service.domain.models import LeaseAuditEvent
from hypermesh_service.persist import (
    MemoryPersistSession,
    OWNER_TENANT_SQL,
    _lease_from_row,
    _sql_row,
    pending_catalog_lab_jobs,
    dump_for_persist,
)
from hypermesh_service.transactional_events import (
    transition,
    projected_event,
    enqueue_projection_event,
)


def commit_decision(
    store,
    lease,
    *,
    expected,
    updates,
    operation,
    reason=None,
    emit=False,
    host_free=False
):
    persist = store._persist

    def apply(payload):
        current = _lease_from_row(payload)
        if any(getattr(current, key) != value for key, value in expected.items()):
            return None
        updated = current.model_copy(update=updates)
        audit = LeaseAuditEvent(
            id=uuid.uuid5(lease.id, operation),
            tenant_id=lease.tenant_id,
            lease_id=lease.id,
            status=updated.status,
            kind=updated.kind,
            class_id=updated.class_id,
            catalog_id=updated.catalog_id,
            recorded_at=datetime.now(UTC),
            reason=reason,
        )
        return updated, audit

    if isinstance(persist, MemoryPersistSession):
        with persist._lease_claim_mu:
            payload = (
                persist.rows.get("leases", {})
                .get(str(lease.tenant_id), {})
                .get(str(lease.id))
            )
            if host_free and lease.device_id is not None:
                device = persist.rows.get("devices", {}).get(str(lease.tenant_id), {}).get(str(lease.device_id), {})
                if device.get("private_host") and not lease.self_use:
                    return None
                if device.get("owner_close_requested_at") or (
                    device.get("lab") and persist.has_pending_catalog_lab(lease.tenant_id, lease.device_id)
                ):
                    return None
                if lease.device_id in persist.reserved_lab_devices(lease.tenant_id):
                    return None
                for other in (
                    persist.rows.get("leases", {})
                    .get(str(lease.tenant_id), {})
                    .values()
                ):
                    if (
                        str(other["id"]) != str(lease.id)
                        and str(other.get("device_id")) == str(lease.device_id)
                        and (
                            other.get("status") in {"paid", "starting", "active"}
                            or other.get("status") == "suspended"
                            and not closing_capacity_memory(persist, other)
                        )
                    ):
                        return None
            result = apply(payload) if payload else None
            if result is None:
                return None
            updated, audit = result
            body = dump_for_persist(updated)
            with transition("leases", lease.id, reason=reason):
                event = projected_event("leases", body) if emit else None
            persist.rows["leases"][str(lease.tenant_id)][str(lease.id)] = deepcopy(body)
            persist.rows.setdefault("lease_audit", {}).setdefault(
                str(lease.tenant_id), {}
            )[str(audit.id)] = dump_for_persist(audit)
            persist._commit_event(event)
    else:
        from hypermesh_service.models import (
            HypermeshLease,
            HypermeshLeaseAudit,
            HypermeshDevice,
            HypermeshModelValidation,
        )

        with persist._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(lease.tenant_id)})
            if host_free and lease.device_id is not None:
                device = session.scalar(
                    select(HypermeshDevice)
                    .where(
                        HypermeshDevice.tenant_id == lease.tenant_id,
                        HypermeshDevice.id == lease.device_id,
                    )
                    .with_for_update()
                )
                if (
                    device is None
                    or not device.enrolled
                    or placement_blocked(device)
                    or (device.lab and session.scalar(
                        pending_catalog_lab_jobs(lease.tenant_id, lease.device_id)
                    ) is not None)
                    or (device.private_host and not lease.self_use)
                    or device.admin_selling_hold
                    or device.leaser_selling_hold
                ):
                    return None
                if (
                    session.scalar(
                        select(HypermeshModelValidation.id)
                        .where(
                            HypermeshModelValidation.tenant_id == lease.tenant_id,
                            HypermeshModelValidation.lab_device_id == lease.device_id,
                            HypermeshModelValidation.state == "planned",
                            HypermeshModelValidation.expires_at > func.now(),
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    return None
                if (
                    session.scalar(
                        select(HypermeshLease.id)
                        .where(
                            HypermeshLease.tenant_id == lease.tenant_id,
                            HypermeshLease.device_id == lease.device_id,
                            HypermeshLease.id != lease.id,
                            or_(
                                HypermeshLease.status.in_(
                                    ["paid", "starting", "active"]
                                ),
                                and_(
                                    HypermeshLease.status == "suspended",
                                    ~closing_capacity_sql(
                                        lease.tenant_id, lease.device_id
                                    ),
                                ),
                            ),
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    return None
            row = session.scalars(
                select(HypermeshLease)
                .where(
                    HypermeshLease.tenant_id == lease.tenant_id,
                    HypermeshLease.id == lease.id,
                )
                .with_for_update()
            ).first()
            payload = (
                session.execute(
                    text(
                        "SELECT row_to_json(l) FROM hypermesh_leases l WHERE tenant_id=:tenant AND id=:id"
                    ),
                    {"tenant": lease.tenant_id, "id": lease.id},
                ).scalar()
                if row is not None
                else None
            )
            result = apply(payload) if payload else None
            if result is None:
                return None
            updated, audit = result
            body = dump_for_persist(updated)
            sql_body = _sql_row("leases", body)
            for key in updates:
                setattr(row, key, sql_body[key])
            # Older writers persisted absent quantity as JSON null. Binding a
            # payment then violates accounting_binding_complete. Normalize only
            # the absent, non-quota binding while this lease row is locked.
            if row.accounting_backend is None and row.accounting_quantity is None:
                row.accounting_quantity = null()
            session.add(
                HypermeshLeaseAudit(**_sql_row("lease_audit", dump_for_persist(audit)))
            )
            session.flush()
            if emit:
                with transition("leases", lease.id, reason=reason):
                    enqueue_projection_event(session, "leases", body)
            session.commit()
    store.leases.setdefault(lease.tenant_id, {})[lease.id] = updated
    store.lease_audit.setdefault(lease.tenant_id, {})[audit.id] = audit
    store._note_read_cache("leases", lease.tenant_id)
    store._note_read_cache("lease_audit", lease.tenant_id)
    return updated


def refresh_lease(store, tenant, identifier):
    lease = store.lease_by_id(tenant, identifier)
    if lease is not None:
        store.leases.setdefault(tenant, {})[identifier] = lease
    return lease


def recovery_candidates(store, tenant):
    persist = store._persist
    if isinstance(persist, MemoryPersistSession):
        rows = list(persist.rows.get("leases", {}).get(str(tenant), {}).values())
    else:
        with persist._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant)})
            rows = (
                session.execute(
                    text(
                        """SELECT row_to_json(l) FROM hypermesh_leases l
                WHERE tenant_id=:tenant AND (
                    status IN ('offered','paid','starting')
                    OR (refund_pending IS NOT NULL AND coalesce(refund_pending->>'state','') != 'acknowledged')
                    OR (creation_intent IS NOT NULL AND creation_intent->>'state' NOT IN ('confirmed', 'funding_declined')
                        AND NOT self_use AND accounting_backend IS NULL
                        AND coalesce(refund_pending->>'state','') != 'acknowledged')
                    OR (status='suspended' AND activated_at IS NULL AND close_requested_at IS NULL
                        AND NOT self_use AND accounting_backend IS NULL
                        AND coalesce(refund_pending->>'state','') != 'acknowledged'))
                ORDER BY created_at,id"""
                    ),
                    {"tenant": tenant},
                )
                .scalars()
                .all()
            )
    found = []
    for row in rows:
        intent, refund = (
            row.get("creation_intent") or {},
            row.get("refund_pending") or {},
        )
        if (
            row["status"] in {"offered", "paid", "starting"}
            or refund
            and refund.get("state") != "acknowledged"
            or intent
            and not row.get("self_use")
            and row.get("accounting_backend") is None
            and intent.get("state") not in {"confirmed", "funding_declined"}
            and refund.get("state") != "acknowledged"
            or row["status"] == "suspended"
            and not row.get("self_use")
            and row.get("accounting_backend") is None
            and not row.get("activated_at")
            and not row.get("close_requested_at")
            and refund.get("state") != "acknowledged"
        ):
            lease = _lease_from_row(row)
            store.leases.setdefault(tenant, {})[lease.id] = lease
            found.append(lease)
    return found


def has_start_job(store, lease):
    from hypermesh_service.persist import _job_from_row
    from hypermesh_service.leases import _start_matches_private_pin

    persist = store._persist
    if isinstance(persist, MemoryPersistSession):
        rows = [
            row
            for row in persist.rows.get("jobs", {})
            .get(str(lease.tenant_id), {})
            .values()
            if row.get("kind") == "lease_start"
            and str(row.get("lease_id")) == str(lease.id)
        ]
    else:
        with persist._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(lease.tenant_id)})
            rows = (
                session.execute(
                    text(
                        """SELECT row_to_json(j) FROM hypermesh_jobs j
                WHERE tenant_id=:tenant AND lease_id=:lease AND kind='lease_start'"""
                    ),
                    {"tenant": lease.tenant_id, "lease": lease.id},
                )
                .scalars()
                .all()
            )
    return any(_start_matches_private_pin(_job_from_row(row), lease) for row in rows)


def closing_capacity_sql(tenant_id, device_id, *, include_failed=False):
    """A stopped and fully revoked suspension no longer occupies its host."""
    from hypermesh_service.models import (
        HypermeshLease,
        HypermeshJob,
        HypermeshRevokedTicket,
        HypermeshTicket,
        HypermeshTunnel,
    )

    stop_ready = (
        select(HypermeshJob.id)
        .where(
            HypermeshJob.tenant_id == tenant_id,
            HypermeshJob.lease_id == HypermeshLease.id,
            HypermeshJob.device_id == device_id,
            HypermeshJob.kind == "lease_stop",
            HypermeshJob.status == "passed",
        )
        .correlate(HypermeshLease)
        .exists()
    )
    revoked = (
        select(HypermeshRevokedTicket.lease_id)
        .where(
            HypermeshRevokedTicket.tenant_id == tenant_id,
            HypermeshRevokedTicket.lease_id == HypermeshLease.id,
        )
        .correlate(HypermeshLease)
        .exists()
    )
    ticket = (
        select(HypermeshTicket.lease_id)
        .where(
            HypermeshTicket.tenant_id == tenant_id,
            HypermeshTicket.lease_id == HypermeshLease.id,
        )
        .correlate(HypermeshLease)
        .exists()
    )
    attached = (
        select(HypermeshTunnel.id)
        .where(
            HypermeshTunnel.tenant_id == tenant_id,
            HypermeshTunnel.lease_id == HypermeshLease.id,
            HypermeshTunnel.status != "revoked",
        )
        .correlate(HypermeshLease)
        .exists()
    )
    close_recorded = HypermeshLease.close_requested_at.is_not(None)
    if include_failed:
        # Failure settlement can bypass renter close. Still require a terminal
        # owner row, a completed stop, revoked credentials and no live tunnel.
        close_recorded = close_recorded | and_(
            HypermeshLease.status == "failed",
            HypermeshLease.failed_at.is_not(None),
            HypermeshLease.ended_at.is_not(None),
        )
    return and_(
        close_recorded,
        revoked,
        ~ticket,
        ~attached,
        stop_ready,
    )


def closing_capacity_memory(persist, lease):
    tenant, identifier = str(lease["tenant_id"]), str(lease["id"])
    rows = lambda table: persist.rows.get(table, {}).get(tenant, {}).values()
    return bool(
        lease.get("close_requested_at")
        and any(
            str(row.get("lease_id")) == identifier for row in rows("revoked_tickets")
        )
        and not any(str(row.get("lease_id")) == identifier for row in rows("tickets"))
        and not any(
            str(row.get("lease_id")) == identifier and row.get("status") != "revoked"
            for row in rows("tunnels")
        )
        and any(
            str(row.get("lease_id")) == identifier
            and str(row.get("device_id")) == str(lease.get("device_id"))
            and row.get("kind") == "lease_stop"
            and row.get("status") == "passed"
            for row in rows("jobs")
        )
    )
