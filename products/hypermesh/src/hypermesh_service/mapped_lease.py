"""Which active lease a tenant-owned key maps to when no model is requested.

There is no scheduled status. paid and starting are upcoming: the key needs
no extra step and maps here once the lease is active. Keys are not deleted
when a lease ends, and they are never owned by a lease.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from hypermesh_service.domain.models import Lease, LeaseStatus, MappedLeaseView

_EPOCH = datetime.min.replace(tzinfo=UTC)


def select_mapped_lease(leases: list[Lease]) -> Lease | None:
    """One active lease, or the most recently activated when several are active."""

    active = [lease for lease in leases if lease.status is LeaseStatus.ACTIVE]
    if not active:
        return None
    if len(active) == 1:
        return active[0]
    return max(active, key=_started)


def mapped_lease_view(leases: list[Lease]) -> MappedLeaseView:
    chosen = select_mapped_lease(leases)
    if chosen is None:
        return MappedLeaseView()
    return MappedLeaseView(lease_id=chosen.id, catalog_id=chosen.catalog_id)


def _started(lease: Lease) -> tuple[datetime, str]:
    started = lease.activated_at or _EPOCH
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (started, str(lease.id))


def leases_for_tenant(store: object, tenant_id: uuid.UUID) -> list[Lease]:
    bucket = store.leases_for(tenant_id)  # type: ignore[attr-defined]
    return [lease for lease in bucket.values() if isinstance(lease, Lease)]
