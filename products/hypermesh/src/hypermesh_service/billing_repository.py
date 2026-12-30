"""Hypermesh-owned delivery evidence and per-lease host-share records."""

from __future__ import annotations

import uuid

from hypermesh_service.delivery_evidence import LeaseDeliveryEvidence
from sqlalchemy import bindparam, func, text
from sqlalchemy.orm import Session

from hypermesh_service.domain.models import placement_blocked

KIND_P2 = "p2_loaded_model"


def load_lease_delivery(
    sync_engine,
    tenant_id: uuid.UUID,
    *,
    billing_record_id: uuid.UUID,
    lease_id: uuid.UUID | None = None,
) -> LeaseDeliveryEvidence | None:
    """Return delivery evidence for the lease stored against this billing row."""

    with Session(sync_engine) as session:
        session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": str(tenant_id)},
        )
        row = session.execute(
            text(
                """
                SELECT
                    l.id,
                    l.device_id,
                    d.loaded_catalog_id,
                    d.loaded_instance_state,
                    d.path_b_state,
                    d.usdc_pubkey,
                    COALESCE(l.host_org_id, d.host_org_id),
                    l.kind,
                    l.activated_at,
                    l.reserved_hours,
                    CASE WHEN l.failed_at IS NULL OR l.activated_at IS NULL
                         THEN l.failed_at ELSE LEAST(l.failed_at, l.contract_until)
                    END,
                    l.billing_record_id,
                    l.status
                FROM hypermesh_leases l
                LEFT JOIN hypermesh_devices d
                    ON d.id = l.device_id
                    AND d.tenant_id = l.tenant_id
                WHERE l.tenant_id = CAST(:tid AS uuid)
                  AND l.billing_record_id = CAST(:bid AS uuid)
                  AND (CAST(:lid AS uuid) IS NULL OR l.id = CAST(:lid AS uuid))
                ORDER BY l.created_at DESC
                LIMIT 1
                """
            ),
            {
                "tid": str(tenant_id),
                "bid": str(billing_record_id),
                "lid": str(lease_id) if lease_id else None,
            },
        ).first()
        if row is None:
            return None
        device_id = row[1]
        host_org = row[6]
        return LeaseDeliveryEvidence(
            lease_id=uuid.UUID(str(row[0])),
            device_id=uuid.UUID(str(device_id)) if device_id else None,
            loaded_catalog_id=row[2],
            loaded_instance_state=row[3],
            path_b_state=row[4],
            host_pubkey=row[5],
            host_org_id=uuid.UUID(str(host_org)) if host_org else None,
            kind=row[7],
            activated_at=row[8],
            reserved_hours=int(row[9]) if row[9] is not None else None,
            failed_at=row[10],
            billing_record_id=uuid.UUID(str(row[11])) if row[11] else None,
            lease_status=str(row[12]) if row[12] is not None else None,
        )


def mark_lease_refunded(
    sync_engine,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
) -> None:
    """Move the stored lease off offered when the window is not delivered."""

    with Session(sync_engine) as session:
        session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": str(tenant_id)},
        )
        session.execute(
            text(
                """
                UPDATE hypermesh_leases
                SET status = 'refunded',
                    ended_at = COALESCE(ended_at, CURRENT_TIMESTAMP),
                    gross_cents = 0
                WHERE tenant_id = :tid
                  AND id = :lid
                  AND status IN ('offered', 'paid')
                """
            ),
            {"tid": str(tenant_id), "lid": str(lease_id)},
        )
        session.commit()










def delivery_by_lease(
    sync_engine, tenant_id: uuid.UUID, lease_id: uuid.UUID
) -> LeaseDeliveryEvidence | None:
    with Session(sync_engine) as session:
        session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": str(tenant_id)},
        )
        billing_id = session.execute(
            text(
                "SELECT billing_record_id FROM hypermesh_leases WHERE tenant_id = :tid AND id = :lid"
            ),
            {"tid": str(tenant_id), "lid": str(lease_id)},
        ).scalar()
    if billing_id is None:
        return None
    return load_lease_delivery(
        sync_engine,
        tenant_id,
        billing_record_id=uuid.UUID(str(billing_id)),
        lease_id=lease_id,
    )


def claim_payment_host(engine, tenant_id, billing_id, lease_id, *, release=False):
    """Serialize payment acceptance on the selected host, scoped to its billing row."""
    from sqlalchemy import and_, or_, select
    from hypermesh_service.persist import pending_catalog_lab_jobs

    from hypermesh_service.models import (
        HypermeshDevice,
        HypermeshJob,
        HypermeshLease,
        HypermeshModelValidation,
        HypermeshRevokedTicket,
        HypermeshTicket,
        HypermeshTunnel,
    )
    with Session(engine) as session:
        session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant_id)})
        device_id = session.scalar(select(HypermeshLease.device_id).where(
            HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
            HypermeshLease.billing_record_id == billing_id))
        if device_id is None:
            return False
        device = session.scalar(select(HypermeshDevice).where(
            HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id).with_for_update())
        lease = session.scalar(select(HypermeshLease).where(
            HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
            HypermeshLease.billing_record_id == billing_id).with_for_update())
        if lease is None or lease.device_id != device_id or lease.activated_at is not None or lease.failed_at is not None:
            return False
        if release:
            if lease.status != "paid":
                return False
            lease.status = "offered"
            session.commit()
            return True
        if device is None or not device.enrolled or placement_blocked(device) or device.private_host or device.admin_selling_hold or device.leaser_selling_hold or lease.status not in ("offered", "paid"):
            return False
        if device.lab and session.scalar(pending_catalog_lab_jobs(tenant_id, device_id)) is not None:
            return False
        # A close timestamp alone is not readiness: revocation and the stop
        # are separate commits. A failed/unfinished preparation still occupies
        # the host. Stop insertion reuses pending/passed jobs across replicas.
        from hypermesh_service.lease_transactions import closing_capacity_sql
        closing_ready = closing_capacity_sql(tenant_id, device_id)
        live = session.scalar(select(HypermeshLease.id).where(
            HypermeshLease.tenant_id == tenant_id, HypermeshLease.device_id == device_id,
            HypermeshLease.id != lease_id,
            or_(
                HypermeshLease.status.in_(("paid", "starting", "active")),
                and_(HypermeshLease.status == "suspended",
                     ~closing_ready),
            )).limit(1))
        lab = session.scalar(select(HypermeshModelValidation.id).where(
            HypermeshModelValidation.tenant_id == tenant_id,
            HypermeshModelValidation.lab_device_id == device_id,
            HypermeshModelValidation.state == "planned",
            HypermeshModelValidation.expires_at > func.now()).limit(1))
        if live is not None or lab is not None:
            return False
        lease.status = "paid"
        session.commit()
        return True


def correct_settled_refund(engine, tenant_id, *, lease_id, billing_record_id,
                           host_org_id, operation_id, expected_gross_cents, expected_reserved_cents):
    """Atomically correct a terminal lease state, with a replay audit.

    payment provider owns refund approval/provider evidence. This owner validates
    its own immutable lease binding, preserves original timestamps, and applies
    only a full correction to zero. A scoped audit ID prevents conflicting reuse.
    """
    import hashlib

    from fastapi import HTTPException

    audit_id = uuid.uuid5(operation_id, f"settled-refund:{tenant_id}:{billing_record_id}:{lease_id}")
    fingerprint = hashlib.sha256(f"{tenant_id}:{billing_record_id}:{lease_id}:{host_org_id}:{operation_id}:{expected_gross_cents}:{expected_reserved_cents}".encode()).hexdigest()
    reason = "late_refund:" + fingerprint
    with Session(engine) as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant_id)})
        row = db.execute(text("""
            SELECT l.billing_record_id, COALESCE(l.host_org_id,d.host_org_id) AS host_org_id,
                   l.status,l.gross_cents,l.kind,l.class_id,l.catalog_id
            FROM hypermesh_leases l LEFT JOIN hypermesh_devices d
              ON d.tenant_id=l.tenant_id AND d.id=l.device_id
            WHERE l.tenant_id=:tid AND l.id=:lid FOR UPDATE OF l
        """), {"tid": tenant_id,"lid":lease_id}).mappings().first()
        if row is None:
            raise HTTPException(404,"Owner lease not found")
        if row["billing_record_id"] != billing_record_id or row["host_org_id"] != host_org_id:
            raise HTTPException(409,"Owner correction scope differs")
        audit = db.execute(text("SELECT reason FROM hypermesh_lease_audit WHERE tenant_id=:tid AND id=:id"),
                           {"tid":tenant_id,"id":audit_id}).scalar_one_or_none()
        if audit is not None:
            if audit != reason or row["status"] != "refunded" or row["gross_cents"] != 0:
                raise HTTPException(409,"Owner correction replay differs")
        else:
            expected_owner_gross = expected_reserved_cents if row["status"] == "failed" else expected_gross_cents
            if (row["status"] not in {"ended","failed","refunded"}
                    or not 0 < expected_gross_cents <= expected_reserved_cents
                    or row["gross_cents"] != expected_owner_gross):
                raise HTTPException(409,"Owner correction requires the original terminal charge")
            db.execute(text("UPDATE hypermesh_leases SET status='refunded', gross_cents=0 WHERE tenant_id=:tid AND id=:lid"),
                       {"tid":tenant_id,"lid":lease_id})
            db.execute(text("""INSERT INTO hypermesh_lease_audit
                (id,tenant_id,lease_id,status,kind,class_id,catalog_id,recorded_at,reason)
                VALUES (:id,:tid,:lid,'refunded',:kind,:class_id,:catalog,CURRENT_TIMESTAMP,:reason)"""),
                       {"id":audit_id,"tid":tenant_id,"lid":lease_id,"kind":row["kind"],
                        "class_id":row["class_id"],"catalog":row["catalog_id"],"reason":reason})
        db.commit()
    return {"source":"hypermesh_settled_refund_correction_v1","operation_id":str(operation_id),
            "lease_id":str(lease_id),"billing_record_id":str(billing_record_id),"host_org_id":str(host_org_id),
            "status":"refunded","gross_cents":0,"audit_id":str(audit_id)}
