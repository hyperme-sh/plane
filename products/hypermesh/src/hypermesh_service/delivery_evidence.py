"""Hypermesh delivery facts exposed to the payment owner."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class LeaseDeliveryEvidence:
    lease_id: uuid.UUID
    device_id: uuid.UUID | None = None
    loaded_catalog_id: str | None = None
    loaded_instance_state: str | None = None
    path_b_state: str | None = None
    host_pubkey: str | None = None
    host_org_id: uuid.UUID | None = None
    kind: str | None = None
    activated_at: datetime | None = None
    reserved_hours: int | None = None
    failed_at: datetime | None = None
    billing_record_id: uuid.UUID | None = None
    lease_status: str | None = None
