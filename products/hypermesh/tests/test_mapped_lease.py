"""Mapped lease is the active one, or the most recently started of several."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.mapped_lease import mapped_lease_view, select_mapped_lease
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)


def _lease(*, status: LeaseStatus, activated_at: datetime | None, catalog_id: str) -> Lease:
    return Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=status,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=catalog_id,
        reserved_hours=1,
        created_at=datetime.now(UTC),
        activated_at=activated_at,
    )


def test_paid_and_starting_are_upcoming_and_not_mapped():
    now = datetime(2026, 9, 1, tzinfo=UTC)
    paid = _lease(status=LeaseStatus.PAID, activated_at=None, catalog_id=CATALOG_LLAMA_8B)
    starting = _lease(status=LeaseStatus.STARTING, activated_at=None, catalog_id=CATALOG_LLAMA_8B)
    assert select_mapped_lease([paid, starting]) is None
    assert mapped_lease_view([paid]).lease_id is None


def test_several_active_leases_use_the_most_recently_started():
    older = _lease(
        status=LeaseStatus.ACTIVE,
        activated_at=datetime(2026, 1, 1, tzinfo=UTC),
        catalog_id="older-model",
    )
    newer = _lease(
        status=LeaseStatus.ACTIVE,
        activated_at=datetime(2026, 6, 1, tzinfo=UTC),
        catalog_id=CATALOG_LLAMA_8B,
    )
    ended = _lease(
        status=LeaseStatus.ENDED,
        activated_at=datetime(2026, 8, 1, tzinfo=UTC),
        catalog_id="ended",
    )
    chosen = select_mapped_lease([older, newer, ended])
    assert chosen is newer
    view = mapped_lease_view([older, newer])
    assert view.lease_id == newer.id
    assert view.catalog_id == CATALOG_LLAMA_8B
    assert select_mapped_lease([older]) is older
