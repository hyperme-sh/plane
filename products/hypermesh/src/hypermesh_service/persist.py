"""Hypermesh persist session. A bounce must not lose seed or live rows.

SQLAlchemy + Alembic + tenant_id + RLS live in controlplane-db (revision 0012).
Tests use MemoryPersistSession so they run without Postgres. Production hydrates
from SQL when DATABASE_URL is a real server. Multi-replica mint/enroll needs
that shared SQL (or one MemoryPersistSession shared by store views in tests):
in-process HypermeshStore memory is a cache and must reload devices from persist.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

logger = logging.getLogger(__name__)

HEARTBEAT_FIELDS = (
    "last_heartbeat_at", "host_name", "host_type", "last_image_hash",
    "last_loaded_model_hash", "last_uptime_s", "last_thermal_c", "sell_state",
    "observed_environment_hash", "environment_changed_at", "certified_environment_hash",
    "hardware_shape_signature", "path_b_state", "path_a",
)


def _require_current_device(current):
    if not current:
        from fastapi import HTTPException

        raise HTTPException(409, "Device enrollment changed")


ADD_LEASE_USAGE_SQL = """
UPDATE hypermesh_leases
SET token_count = token_count + :tokens,
    loaded_hours = loaded_hours + :loaded_hours
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = 'active'
  AND failed_at IS NULL
RETURNING token_count, loaded_hours
"""

CLAIM_LEASE_STATUS_SQL = """
UPDATE hypermesh_leases
SET status = :status
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = :expect_status
  AND failed_at IS NULL
RETURNING id
"""

CLAIM_LEASE_FAILED_AT_SQL = """
UPDATE hypermesh_leases
SET failed_at = :failed_at
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = :expect_status
  AND failed_at IS NULL
RETURNING id
"""

CLAIM_LEASE_STATUS_AND_CLOSE_SQL = """
UPDATE hypermesh_leases
SET status = :status, close_requested_at = :close_requested_at
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = :expect_status
  AND failed_at IS NULL
RETURNING id
"""

RECONCILE_ENDED_LEASE_SQL = """
UPDATE hypermesh_leases
SET status = 'suspended', close_requested_at = :close_requested_at, ended_at = NULL
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = 'ended'
  AND failed_at IS NULL
  AND close_requested_at IS NULL
  AND ended_at = :close_requested_at
RETURNING id
"""

# Transaction-local compatibility capability: old replicas remain valid legacy
# writers but may not mutate neutral allocations they cannot reconcile.
OWNER_TENANT_SQL = "SELECT set_config('app.current_tenant_id', :tid, true), set_config('app.plane_accounting_writer', '1', true), set_config('app.plane_organization_accounting_writer', '1', true)"

FINISH_LEASE_CLOSE_SQL = """
UPDATE hypermesh_leases
SET status = COALESCE(:status, status), ended_at = :ended_at, gross_cents = :gross_cents,
    accounting_reconciliation = CAST(:accounting_reconciliation AS jsonb)
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = :expect_status
  AND failed_at IS NULL
  AND ended_at IS NULL
  AND (CAST(:status AS text) IS NULL OR close_requested_at IS NOT NULL)
RETURNING id
"""

CLAIM_LEASE_STATUS_AND_FAILED_AT_SQL = """
UPDATE hypermesh_leases
SET status = :status, failed_at = :failed_at
WHERE id = :id
  AND tenant_id = :tenant_id
  AND status = :expect_status
  AND failed_at IS NULL
RETURNING id
"""

from hypermesh_service.auditor import AuditorTicket
from hypermesh_service.privilege_grant import PrivilegeGrant
from hypermesh_service.domain.models import (
    placement_blocked,
    CatalogEntry,
    CertJob,
    Device,
    DeviceHealth,
    FleetAlert,
    FleetHealthConfig,
    HardwareClass,
    IssuedTicket,
    Lease,
    LeaseAuditEvent,
    P2Usage,
    PathAAttest,
    ScorecardRecord,
    GatewayMetric,
    GatewayRecord,
    PricingAlert,
    PricingCostInput,
    PricingFill,
    PricingOrder,
    PricingPool,
    PricingPoolPrice,
    PricingRound,
    Site,
    SiteMachineToken,
    Tunnel,
    persist_dump,
)

def _parse_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _parse_dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _read_sql_payload(table: str, row: Any) -> dict[str, Any]:
    """Materialize persisted authority without applying ordinary write rules."""
    payload = {column.key: getattr(row, column.key) for column in row.__table__.columns}
    if table == "classes":
        payload["id"] = row.class_id
    elif table == "catalog":
        payload["id"] = row.catalog_id
    return payload


def _row_key(table: str, row: Any, key_attr: str) -> object:
    if table == "pricing_pool_prices":
        return f"{row.round_id}|{row.pool_id}"
    return getattr(row, key_attr)


def _require_dt(value: object) -> datetime:
    parsed = _parse_dt(value)
    if parsed is None:
        raise ValueError("expected datetime")
    return parsed


class WireGuardKeyConflict(ValueError):
    """The public key is already bound to another registration, including archived rows."""

    def __init__(self) -> None:
        super().__init__("WireGuard key already registered; generate a fresh key")


def tunnel_lock_keys(tenant_id: uuid.UUID) -> tuple[int, int]:
    digest = hashlib.sha256(f"hypermesh-tunnel-allocation:{tenant_id}".encode()).digest()
    return (int.from_bytes(digest[:4], "big", signed=True),
            int.from_bytes(digest[4:8], "big", signed=True))


class PersistSession(Protocol):
    def payment_callback_lock(self, tenant_id: uuid.UUID, billing_record_id: uuid.UUID,
                              lease_id: uuid.UUID | None = None): ...

    def tunnel_allocation_lock(self, tenant_id: uuid.UUID): ...

    def hydrate(self, store: Any) -> None: ...

    def upsert(self, table: str, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]) -> None: ...

    def upsert_heartbeat(self, device: dict[str, Any], health: dict[str, Any] | None) -> None: ...

    def delete(self, table: str, tenant_id: uuid.UUID, key: object) -> None: ...

    def snapshot(self) -> dict[str, Any]: ...

    def load_rows(self, table: str, tenant_id: uuid.UUID, *, strict: bool = False) -> dict[str, dict[str, Any]]: ...

    def load_lease_row(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> dict[str, Any] | None: ...

    def renter_for_gateway_lease(self, tenant_id: uuid.UUID, gateway_id: uuid.UUID, lease_id: uuid.UUID) -> uuid.UUID | None: ...

    def load_rows_snapshot(
        self, tables: tuple[str, ...], tenant_id: uuid.UUID
    ) -> dict[str, dict[str, dict[str, Any]]]: ...

    def try_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> bool: ...

    def release_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> None: ...

    def insert_pricing_round_once(
        self, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> bool: ...

    def insert_site_once(self, tenant_id: uuid.UUID, payload: dict[str, Any]) -> bool: ...

    def assign_site_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID, revoked_at: datetime
    ) -> int: ...

    def insert_site_token_if_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID | None, payload: dict[str, Any]
    ) -> bool: ...

    def bind_device_site_if_owner(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID, site_id: str, owner_org: uuid.UUID
    ) -> bool: ...

    def admit_meter_batch(self, tenant_id, lease_id, **values): ...

    def record_pending_meter(self, tenant_id, lease_id, **reading): ...
    def finish_meter(self, tenant_id, lease_id, sender): ...

    def record_meter_reading(self, tenant_id, lease_id, *, meter, quantity, batch_id): ...

    def add_lease_usage(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, *, tokens: int, loaded_hours: int
    ) -> tuple[int, int] | None: ...

    def insert_job_if_site_token_live(
        self, tenant_id: uuid.UUID, token_id: uuid.UUID, payload: dict[str, Any], now: datetime
    ) -> bool: ...

    def load_site_token_by_hash(self, secret_hash: str) -> dict[str, Any] | None: ...

    def compare_and_set_job_result(self, tenant_id: uuid.UUID, job_id: uuid.UUID, updates: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]: ...

    def set_reboot_hold(self, tenant_id, device_id, held):
        raise NotImplementedError

    def host_privacy(self, tenant_id, device_id, owner_org, private=None):
        ...

    def set_selling_hold(self, tenant_id, device_id, authority, held):
        ...

    def reserve_lab_jobs(self, tenant_id: uuid.UUID, device_id: uuid.UUID, jobs: tuple[dict[str, Any], ...]) -> bool: ...

    def insert_lease_unless_lab_reserved(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID | None, key: object, payload: dict[str, Any], *, expected_created_at: datetime | None = None, recover_created_at: datetime | None = None
    ) -> bool: ...

    def renew_provisional_claim(self, tenant_id: uuid.UUID, lease_id: uuid.UUID, expected_created_at: datetime | None = None, renewed_at: datetime | None = None) -> bool: ...

    def release_provisional_claim(self, tenant_id: uuid.UUID, lease_id: uuid.UUID, expected_created_at: datetime, *, retain_receipt: bool = False) -> bool: ...

    def expire_provisional_request_claim(self, tenant_id: uuid.UUID, lease_id: uuid.UUID, request_hash: str) -> bool: ...

    def has_lease_completion(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> bool: ...

    def insert_stop_once(self, tenant_id, lease_id, key, payload) -> dict[str, Any] | None: ...

    def insert_pending_start_once(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    def reserved_lab_devices(self, tenant_id: uuid.UUID) -> set[uuid.UUID]: ...

    def compare_and_set_lease(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        *,
        expect_status: str,
        status: str | None = None,
        failed_at: datetime | None = None,
        close_requested_at: datetime | None = None,
        ended_at: datetime | None = None,
        gross_cents: int | None = None,
        accounting_reconciliation: dict | None = None,
        private_open: bool = False,
        lab_free: bool = False,
        contract_live: bool = False,
        reconcile_ended: bool = False,
    ) -> bool: ...

    def load_lease_rows_with_status(
        self, tenant_id: uuid.UUID, statuses: frozenset[str]
    ) -> dict[str, dict[str, Any]]: ...

    def known_tenant_ids(self) -> list[uuid.UUID]: ...


# A provisional lease claim holds its host against lab validation for this long.
PROVISIONAL_CLAIM_SECONDS = 120
# Fresh provisional claims one renter may hold at once, across hosts.
PROVISIONAL_CLAIMS_PER_RENTER = 3


def _can_assign_lab(device):
    from hypermesh_service.recertification import certification_current

    return (device.enrolled and device.archived_at is None and device.lab
            and device.host_type == "model" and not placement_blocked(device)
            and not device.reboot_required and device.path_b_state == "green"
            and certification_current(device))


def pending_catalog_lab_jobs(tenant_id, device_id):
    from sqlalchemy import select
    from hypermesh_service.models import HypermeshJob

    return select(HypermeshJob.id).where(
        HypermeshJob.tenant_id == tenant_id,
        HypermeshJob.device_id == device_id,
        HypermeshJob.kind.in_(("lab_pull", "path_b")),
        HypermeshJob.catalog_id.is_not(None),
        HypermeshJob.status == "pending",
    ).limit(1)


def _is_provisional(payload: dict[str, Any]) -> bool:
    status = getattr(payload.get("status"), "value", payload.get("status"))
    return str(status) == "offered" and not payload.get("billing_record_id")


def pricing_round_lock_keys(tenant_id: uuid.UUID, round_id: str) -> tuple[int, int]:
    """Two int4 keys for ``pg_try_advisory_lock``. Same pair always locks the same round."""

    digest = hashlib.sha256(f"{tenant_id}\0{round_id}".encode()).digest()
    return (
        int.from_bytes(digest[0:4], "big", signed=True),
        int.from_bytes(digest[4:8], "big", signed=True),
    )


def _start_payload_matches_pin(payload, pin, device_id):
    if not pin:
        return not str(payload.get("source_ref") or "").startswith("hmblob:")
    target = pin["target"]
    return (
        str(payload.get("device_id")) == str(device_id)
        and payload.get("source_ref") == f"hmblob:{target['revision_id']}"
        and payload.get("catalog_id") == f"private-{uuid.UUID(pin['validation_id']).hex}"
        and payload.get("file_hash") == f"sha256:{target['file_sha256']}"
        and payload.get("size_bytes") == target["size_bytes"]
        and payload.get("image_ref") == target["runtime_image"]
        and payload.get("runtime") == target["runtime"]
    )


class MemoryPersistSession:
    """In-process row store. A new HypermeshStore on the same session reloads rows."""

    @contextmanager
    def payment_callback_lock(self, tenant_id, billing_record_id, lease_id=None):
        key = (tenant_id, billing_record_id)
        with self._lease_claim_mu:
            acquired = key not in self._payment_callback_keys
            if acquired:
                self._payment_callback_keys.add(key)
        try:
            yield acquired
        finally:
            if acquired:
                with self._lease_claim_mu:
                    self._payment_callback_keys.remove(key)

    def __init__(self, rows: dict[str, dict[str, dict[str, Any]]] | None = None) -> None:
        self.outbox = {}
        self.event_sink = None
        self._pricing_round_locks: set[tuple[str, str]] = set()
        self._pricing_round_mu = threading.Lock()
        self._lease_claim_mu = threading.Lock()
        self._payment_callback_keys: set[tuple[uuid.UUID, uuid.UUID]] = set()
        self._token_attempts = {}
        self._device_write_mu = threading.Lock()
        self._tunnel_allocation_mu = threading.Lock()
        self.rows: dict[str, dict[str, dict[str, Any]]] = rows or {
            "classes": {},
            "devices": {},
            "catalog": {},
            "leases": {},
            "lease_audit": {},
            "jobs": {},
            "tunnels": {},
            "scorecards": {},
            "gateways": {},
            "metrics": {},
            "tickets": {},
            "revoked_tickets": {},
            "site_tokens": {},
            "sites": {},
            "auditor_tickets": {},
            "privilege_grants": {},
            "device_health": {},
            "fleet_alerts": {},
            "fleet_health_config": {},
            "pricing_pools": {},
            "pricing_rounds": {},
            "pricing_pool_prices": {},
            "pricing_orders": {},
            "pricing_fills": {},
            "pricing_cost_inputs": {},
            "pricing_alerts": {},
        }

    @contextmanager
    def tunnel_allocation_lock(self, tenant_id: uuid.UUID):
        # Shared by all store views, matching the database allocator exclusion.
        if not self._tunnel_allocation_mu.acquire(blocking=False):
            raise ValueError("WireGuard allocation busy; retry")
        try:
            yield
        finally:
            self._tunnel_allocation_mu.release()

    def snapshot(self) -> dict[str, Any]:
        return {
            table: {tid: dict(items) for tid, items in by_tenant.items()}
            for table, by_tenant in self.rows.items()
        }

    def _commit_event(self,event):
        if event is None:return
        identifier,envelope=event
        if identifier in self.outbox:return
        self.outbox[identifier]=envelope.model_dump(mode='json')
        if self.event_sink is not None:
            self.event_sink.append(dict(tenant_id=envelope.tenant_id,event_type=envelope.event_type,
                payload=envelope.payload,correlation_id=envelope.correlation_id))

    def upsert_heartbeat(self, device: dict[str, Any], health: dict[str, Any] | None) -> None:
        from hypermesh_service.transactional_events import projected_event

        with self._lease_claim_mu:
            tenant = device["tenant_id"]
            with self._device_write_mu:
                row = self.rows["devices"].get(str(tenant), {}).get(str(device["id"]))
                _require_current_device(row and row.get("enrolled") and not row.get("archived_at")
                                        and row.get("device_secret_hash") == device.get("device_secret_hash")
                                        and row.get("credential_prefix") == device.get("credential_prefix"))
                row.update({field: device[field] for field in HEARTBEAT_FIELDS})
            self._commit_event(projected_event("devices", device))
            if health is not None:
                self.upsert("device_health", tenant, device["id"], health)

    def upsert(self, table: str, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]) -> None:
        from hypermesh_service.transactional_events import projected_event
        event = projected_event(table, payload)
        if table == "devices":
            # Match the global SQL key index, including retired registrations.
            with self._device_write_mu:
                public_key = payload.get("wg_public_key")
                if public_key is not None:
                    for tid, rows in self.rows.get("devices", {}).items():
                        for device_id, existing in rows.items():
                            if (tid, device_id) != (str(tenant_id), str(key)) and existing.get("wg_public_key") == public_key:
                                raise WireGuardKeyConflict()
                bucket = self.rows.setdefault(table, {}).setdefault(str(tenant_id), {})
                existing = bucket.get(str(key), {})
                bucket[str(key)] = dict(payload, **{
                    name: existing.get(name, False) for name in ("leaser_selling_hold", "admin_selling_hold", "private_host", "reboot_required")
                })
            self._commit_event(event)
            return
        bucket = self.rows.setdefault(table, {}).setdefault(str(tenant_id), {})
        bucket[str(key)] = payload
        self._commit_event(event)

    def delete(self, table: str, tenant_id: uuid.UUID, key: object) -> None:
        bucket = self.rows.setdefault(table, {}).setdefault(str(tenant_id), {})
        bucket.pop(str(key), None)

    def hydrate(self, store: Any) -> None:
        apply_snapshot(store, self.rows)

    def load_rows(self, table: str, tenant_id: uuid.UUID, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        bucket = self.rows.get(table, {}).get(str(tenant_id), {})
        return {key: dict(payload) for key, payload in bucket.items()}

    def renter_for_gateway_lease(self, tenant_id, gateway_id, lease_id):
        with self._lease_claim_mu:
            tenant, key = str(tenant_id), str(lease_id)
            ticket = self.rows.get("tickets", {}).get(tenant, {}).get(key)
            lease = self.rows.get("leases", {}).get(tenant, {}).get(key)
            if (
                ticket is None or lease is None or ticket.get("status") != "active"
                or str(ticket["assigned_gateway_id"]) != str(gateway_id)
            ):
                return None
            return uuid.UUID(str(lease["renter_user_id"]))

    def load_rows_snapshot(
        self, tables: tuple[str, ...], tenant_id: uuid.UUID
    ) -> dict[str, dict[str, dict[str, Any]]]:
        with self._lease_claim_mu:
            return {table: self.load_rows(table, tenant_id) for table in tables}

    def try_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> bool:
        """In-process stand-in for ``pg_try_advisory_lock``. Shared by stores on this session."""

        key = (str(tenant_id), round_id)
        with self._pricing_round_mu:
            if key in self._pricing_round_locks:
                return False
            self._pricing_round_locks.add(key)
            return True

    def release_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> None:
        key = (str(tenant_id), round_id)
        with self._pricing_round_mu:
            self._pricing_round_locks.discard(key)

    def insert_pricing_round_once(
        self, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> bool:
        """Insert a round. An existing round_id or idempotency key is left untouched."""

        round_id = str(payload.get("round_id") or key)
        idempotency_key = str(payload.get("idempotency_key") or "")
        with self._pricing_round_mu:
            buckets = self.rows.setdefault("pricing_rounds", {})
            for tid, bucket in buckets.items():
                if round_id in bucket:
                    return False
                if tid == str(tenant_id) and idempotency_key:
                    for row in bucket.values():
                        if str(row.get("idempotency_key") or "") == idempotency_key:
                            return False
            self.upsert("pricing_rounds", tenant_id, round_id, payload)
            return True

    def insert_site_once(self, tenant_id: uuid.UUID, payload: dict[str, Any]) -> bool:
        """Insert a site row. An existing row for the site_id is left untouched."""

        site_id = str(payload["site_id"])
        with self._device_write_mu:
            bucket = self.rows.setdefault("sites", {}).setdefault(str(tenant_id), {})
            if site_id in bucket:
                return False
            bucket[site_id] = payload
            return True

    def assign_site_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID, revoked_at: datetime
    ) -> int:
        """Set the owner and revoke the site's live tokens under one lock."""

        with self._device_write_mu:
            sites = self.rows.setdefault("sites", {}).setdefault(str(tenant_id), {})
            sites[site_id] = {**sites[site_id], "owner_org": str(owner_org)}
            tokens = self.rows.setdefault("site_tokens", {}).setdefault(str(tenant_id), {})
            revoked = 0
            for key, payload in list(tokens.items()):
                if payload.get("site_id") == site_id and not payload.get("revoked_at"):
                    tokens[key] = {**payload, "revoked_at": revoked_at.isoformat()}
                    revoked += 1
            return revoked

    def insert_site_token_if_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID | None, payload: dict[str, Any]
    ) -> bool:
        """Insert a site token only while the site's owner is still owner_org.

        owner_org None means the site must still have no owner.
        """

        with self._device_write_mu:
            site = self.rows.get("sites", {}).get(str(tenant_id), {}).get(site_id)
            if site is None or str(site.get("owner_org") or "") != str(owner_org or ""):
                return False
            tokens = self.rows.setdefault("site_tokens", {}).setdefault(str(tenant_id), {})
            tokens[str(payload["id"])] = dict(payload)
            return True

    def bind_device_site_if_owner(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID, site_id: str, owner_org: uuid.UUID
    ) -> bool:
        """Set a device's site_id only while owner_org still owns the site."""

        with self._device_write_mu:
            site = self.rows.get("sites", {}).get(str(tenant_id), {}).get(site_id)
            if site is None or str(site.get("owner_org") or "") != str(owner_org):
                return False
            devices = self.rows.get("devices", {}).get(str(tenant_id), {})
            row = devices.get(str(device_id))
            if row is None:
                return False
            devices[str(device_id)] = {**row, "site_id": site_id}
            return True

    def record_token_attempt(self, tenant, lease, attempt, document, *, final):
        key = (tenant, lease, attempt)
        with self._lease_claim_mu:
            row = self._token_attempts.get(key)
            if not final:
                live = self.rows.get("leases", {}).get(str(tenant), {}).get(str(lease), {})
                if row is None and live.get("status") == "active" and not live.get("failed_at"):
                    row = self._token_attempts[key] = (document, None)
                return row if row and row[0] == document else None
            if not row or any(row[0][k] != document[k] for k in ("recipe", "model")):
                return None
            if row[0].get("model_revision") is not None and row[0]["model_revision"] != document.get("model_revision"):
                return None
            if row[1] is not None:
                return row if row[1] == document else None
            if any(k[:2] == key[:2] and v[1] and v[1]["execution_id"] == document["execution_id"]
                   for k, v in self._token_attempts.items()):
                return None
            self._token_attempts[key] = (row[0], document)
            return self._token_attempts[key]

    def admit_meter_batch(self, tenant_id, lease_id, *, batch_id, gateway_id, meters):
        from hypermesh_service.meter_admission import document,check
        from hypermesh_service.meter_readings import MeterReadingError
        doc=document(tenant_id,lease_id,batch_id,gateway_id,meters)
        with self._lease_claim_mu:
            lease=self.rows.get('leases',{}).get(str(tenant_id),{}).get(str(lease_id))
            if lease is None:return None
            rows=self.rows.setdefault('meter_admissions',{}).setdefault(str(tenant_id),{})
            key=f"{lease_id}:{doc['batch_id']}"
            if key in rows:
                if rows[key]!=doc:raise MeterReadingError('conflicting_admission')
                return dict(doc)
            ticket=self.rows.get('tickets',{}).get(str(tenant_id),{}).get(str(lease_id))
            assigned=any(str(t.get('lease_id'))==str(lease_id) and str(t.get('assigned_gateway_id'))==str(gateway_id) and str(t.get('status'))=='allocated' for t in self.rows.get('tunnels',{}).get(str(tenant_id),{}).values())
            check(lease,ticket,assigned,doc)
            rows[key]=dict(doc)
            return dict(doc)

    def record_pending_meter(self, tenant_id, lease_id, **values):
        from copy import deepcopy
        from hypermesh_service.meter_forwarding import active, command, notification
        from hypermesh_service.meter_readings import validate, new_reading, replay
        gateway_id=values.pop('gateway_id',None)
        validate(**values)
        with self._lease_claim_mu:
            lease = self.rows.get('leases', {}).get(str(tenant_id), {}).get(str(lease_id))
            if lease is None:return None
            admission=self.rows.get('meter_admissions',{}).get(str(tenant_id),{}).get(f"{lease_id}:{values['batch_id']}")
            if gateway_id is not None:
                original=(lease.get('creation_intent') or {}).get('meter_gateway_id')
                if original is not None and original!=str(gateway_id):
                    from hypermesh_service.meter_readings import MeterReadingError
                    raise MeterReadingError('gateway_not_assigned')
            key=f"{lease_id}:{values['meter']}:{values['batch_id']}"
            readings=self.rows.get('meter_readings', {}).get(str(tenant_id), {})
            forwards=self.rows.get('meter_forwards', {}).get(str(tenant_id), {})
            prior=readings.get(key)
            if gateway_id is not None:
                from hypermesh_service.meter_admission import allow_buffered, check
                legacy_replay=bool(prior and prior['id'] in forwards and original==str(gateway_id))
                if prior and prior['id'] in forwards and admission is None and original is None:
                    legacy_replay=any(str(t.get('lease_id'))==str(lease_id) and str(t.get('assigned_gateway_id'))==str(gateway_id) and str(t.get('status'))=='allocated' for t in self.rows.get('tunnels',{}).get(str(tenant_id),{}).values())
                if not legacy_replay:
                    allow_buffered({} if prior and prior['id'] in forwards else lease, admission,gateway_id,values['meter'])
                if not (prior and prior['id'] in forwards):
                    ticket=self.rows.get('tickets',{}).get(str(tenant_id),{}).get(str(lease_id))
                    assigned=any(str(t.get('lease_id'))==str(lease_id) and str(t.get('assigned_gateway_id'))==str(gateway_id) and str(t.get('status'))=='allocated' for t in self.rows.get('tunnels',{}).get(str(tenant_id),{}).values())
                    check(lease,ticket,assigned,{'gateway_id':str(gateway_id),'meters':[values['meter']]})
            if prior and prior['id'] in forwards:return replay(prior, values['quantity'])
            if (lease.get('creation_intent') or {}).get('meter_terms',{}).get('trusted_runtime'):
                from hypermesh_service.meter_readings import MeterReadingError
                raise MeterReadingError('trusted_recovery_required')
            if gateway_id is None:active(lease)
            reading=prior or new_reading(tenant_id, lease_id, **values)
            if prior:replay(prior, values['quantity'])
            payload=command(lease,reading)
            envelope=notification(reading)
            if self.event_sink is not None:self.event_sink.append(dict(tenant_id=envelope.tenant_id,event_type=envelope.event_type,payload=envelope.payload,correlation_id=envelope.correlation_id))
            self.rows.setdefault('meter_readings', {}).setdefault(str(tenant_id), {})[key]=dict(reading)
            self.rows.setdefault('meter_forwards', {}).setdefault(str(tenant_id), {})[reading['id']]=deepcopy(payload)
            self.outbox[reading['id']]=envelope.model_dump(mode='json')
            return reading

    def finish_meter(self, tenant_id, lease_id, sender):
        from hypermesh_service.meter_forwarding import terms
        from hypermesh_service.meter_readings import MeterReadingError
        with self._lease_claim_mu:
            lease=self.rows['leases'][str(tenant_id)][str(lease_id)]
            if str(lease['status'])=='active' and not lease.get('failed_at') and not lease.get('close_requested_at'):
                raise MeterReadingError('lease_not_stopped')
            resource='lease:'+str(lease_id)
            if any(v['terms']['resource']==resource for v in self.rows.get('meter_forwards',{}).get(str(tenant_id),{}).values()):
                raise MeterReadingError('readings_pending')
            sender.settle(terms(lease))
            return {'status':'digest_settled'}

    def record_meter_reading(self, tenant_id, lease_id, *, meter, quantity, batch_id):
        from hypermesh_service.meter_readings import validate, check_terms, new_reading, replay
        validate(meter, quantity, batch_id)
        with self._lease_claim_mu:
            lease = self.rows.get('leases', {}).get(str(tenant_id), {}).get(str(lease_id))
            if lease is None:
                return None
            readings = self.rows.setdefault('meter_readings', {}).setdefault(str(tenant_id), {})
            key = f'{lease_id}:{meter}:{batch_id}'
            if key in readings:
                return replay(readings[key], quantity)
            check_terms(lease, meter)
            result = new_reading(tenant_id, lease_id, meter, quantity, batch_id)
            readings[key] = dict(result)
            return result

    def add_lease_usage(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, *, tokens: int, loaded_hours: int
    ) -> tuple[int, int] | None:
        """Same predicate as ``ADD_LEASE_USAGE_SQL``. Returns the new counters."""

        with self._lease_claim_mu:
            row = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(lease_id))
            if row is None:
                return None
            current = getattr(row.get("status"), "value", row.get("status"))
            if str(current or "") != "active" or row.get("failed_at") not in (None, ""):
                return None
            usage = dict(row.get("usage") or {})
            token_count = int(usage.get("token_count", row.get("token_count") or 0)) + tokens
            hours = int(usage.get("loaded_hours", row.get("loaded_hours") or 0)) + loaded_hours
            row["token_count"] = token_count
            row["loaded_hours"] = hours
            if "usage" in row:
                row["usage"] = {**usage, "token_count": token_count, "loaded_hours": hours}
            return token_count, hours

    def insert_job_if_site_token_live(
        self, tenant_id: uuid.UUID, token_id: uuid.UUID, payload: dict[str, Any], now: datetime
    ) -> bool:
        """Insert a job only while the site token is neither revoked nor expired."""

        with self._device_write_mu:
            token = self.rows.get("site_tokens", {}).get(str(tenant_id), {}).get(str(token_id))
            if token is None or token.get("revoked_at"):
                return False
            expires = token.get("expires_at")
            if expires and _require_dt(expires) <= now:
                return False
            jobs = self.rows.setdefault("jobs", {}).setdefault(str(tenant_id), {})
            jobs[str(payload["id"])] = dict(payload)
            return True

    def load_site_token_by_hash(self, secret_hash: str) -> dict[str, Any] | None:
        """The site-token row for this hash, from any tenant."""

        with self._device_write_mu:
            for by_id in self.rows.get("site_tokens", {}).values():
                for payload in by_id.values():
                    if payload.get("secret_hash") == secret_hash:
                        return dict(payload)
        return None

    def known_tenant_ids(self) -> list[uuid.UUID]:
        """Tenants with persisted lease rows."""

        found: list[uuid.UUID] = []
        for key, bucket in self.rows.get("leases", {}).items():
            if not bucket:
                continue
            try:
                found.append(uuid.UUID(str(key)))
            except ValueError:
                continue
        return found

    def load_lease_row(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> dict[str, Any] | None:
        with self._lease_claim_mu:
            row = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(lease_id))
            return dict(row) if row is not None else None

    def load_lease_rows_with_status(
        self, tenant_id: uuid.UUID, statuses: frozenset[str]
    ) -> dict[str, dict[str, Any]]:
        """Lease rows whose status is in ``statuses``. Same shape as ``load_rows``."""

        bucket = self.rows.get("leases", {}).get(str(tenant_id), {})
        found: dict[str, dict[str, Any]] = {}
        for key, payload in bucket.items():
            current = getattr(payload.get("status"), "value", payload.get("status"))
            if str(current or "") in statuses:
                found[key] = dict(payload)
        return found

    def compare_and_set_job_result(self, tenant_id: uuid.UUID, job_id: uuid.UUID, updates: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        with self._lease_claim_mu:
            row = self.rows.get("jobs", {}).get(str(tenant_id), {}).get(str(job_id))
            if row is None:
                return False, None
            won = str(getattr(row.get("status"), "value", row.get("status"))) == "pending"
            if "certification_evidence" in updates and row.get("certification_evidence") is not None:
                won = False
            if won:
                row.update(updates)
            return won, dict(row)

    def set_reboot_hold(self, tenant_id, device_id, held):
        with self._device_write_mu:
            row = self.rows.get("devices", {}).get(str(tenant_id), {}).get(str(device_id))
            if row is not None:
                row["reboot_required"] = held

    def host_privacy(self, tenant_id, device_id, owner_org, private=None):
        with self._lease_claim_mu, self._device_write_mu:
            row = self.rows["devices"].get(str(tenant_id), {}).get(str(device_id))
            if row is None or str(row["host_org_id"]) != str(owner_org) or row.get("archived_at"):
                return None
            if private is not None:
                row["private_host"] = private
            return bool(row.get("private_host", False))

    def set_selling_hold(self, tenant_id, device_id, authority, held):
        if authority not in ("admin", "leaser"):
            raise ValueError("Unknown selling authority")
        with self._lease_claim_mu, self._device_write_mu:
            row = self.rows["devices"].get(str(tenant_id), {}).get(str(device_id))
            if row is None:
                return None
            row[authority + "_selling_hold"] = held
            return {name: bool(row.get(name + "_selling_hold")) for name in ("admin", "leaser")}

    def has_pending_catalog_lab(self, tenant_id, device_id):
        return any(
            str(job["device_id"]) == str(device_id)
            and job["kind"] in {"lab_pull", "path_b"}
            and job.get("catalog_id") is not None
            and job["status"] == "pending"
            for job in self.load_rows("jobs", tenant_id).values()
        )

    def reserve_lab_jobs(self, tenant_id, device_id, jobs):
        with self._lease_claim_mu, self._device_write_mu:
            row = self.rows.get("devices", {}).get(str(tenant_id), {}).get(str(device_id))
            if (not row or not _can_assign_lab(_device_from_row(row))
                    or row.get("observed_environment_hash") != jobs[-1].get("environment_hash")):
                return False
            if device_id in self.reserved_lab_devices(tenant_id):
                return False
            if any(str(job["device_id"]) == str(device_id) and job["status"] == "pending"
                   for job in self.load_rows("jobs", tenant_id).values()):
                return False
            cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
            if any(str(lease.get("device_id")) == str(device_id)
                   and (lease["status"] in {"paid", "starting", "active", "suspended"}
                        or (_is_provisional(lease) and _require_dt(lease["created_at"]) > cutoff))
                   for lease in self.load_rows("leases", tenant_id).values()):
                return False
            bucket = self.rows.setdefault("jobs", {}).setdefault(str(tenant_id), {})
            bucket.update((str(job["id"]), job) for job in jobs)
            return True

    def insert_lease_unless_lab_reserved(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID | None, key: object, payload: dict[str, Any], *, expected_created_at: datetime | None = None, recover_created_at: datetime | None = None
    ) -> bool:
        with self._lease_claim_mu:
            if recover_created_at is not None:
                current = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(key))
                if (current is None or current.get("billing_record_id") is not None
                        or _require_dt(current["created_at"]) != recover_created_at
                        or not payload.get("offer_request_sha256")
                        or current.get("offer_request_sha256") != payload["offer_request_sha256"]
                        or not (current.get("status") == "failed" or (_is_provisional(current)
                            and _require_dt(current["created_at"]) <= datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)))):
                    return False
                payload = dict(payload) | {key: current.get(key) for key in ("ruleset_version", "throughput_map_version", "processing_fee_policy")}
            if expected_created_at is not None:
                current = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(key))
                if current is None or not _is_provisional(current) or _require_dt(current["created_at"]) != expected_created_at:
                    return False
            if (expected_created_at is None and recover_created_at is None
                    and (_is_provisional(payload) or payload.get("ruleset_version") == "test-marketplace-delegation/v1")
                    and str(key) in self.rows.get("leases", {}).get(str(tenant_id), {})):
                return False
            target = self.rows["devices"].get(str(tenant_id), {}).get(str(device_id), {})
            if ((target.get("private_host") and not payload.get("self_use"))
                    or target.get("admin_selling_hold") or target.get("leaser_selling_hold")
                    or target.get("reboot_required") or target.get("owner_close_requested_at")
                    or (target.get("lab") and self.has_pending_catalog_lab(tenant_id, device_id))):
                return False
            if payload.get('accounting_backend') and device_id is not None:
                for other in self.rows.get('leases',{}).get(str(tenant_id),{}).values():
                    if (str(other.get('device_id'))==str(device_id) and str(other.get('id'))!=str(key)
                        and str(other.get('status')) in {'paid','starting','active','suspended'}):
                        return False
            if (payload.get("self_use") or payload.get("ruleset_version") == "test-marketplace-delegation/v1") and device_id is not None:
                device = self.rows.get("devices", {}).get(str(tenant_id), {}).get(str(device_id))
                if (device is None or not device.get("enrolled")
                        or str(device.get("host_org_id")) != str(payload.get("host_org_id"))):
                    return False
                for row in self.rows.get("leases", {}).get(str(tenant_id), {}).values():
                    if (str(row.get("device_id")) == str(device_id) and str(row.get("id")) != str(key)
                            and str(row.get("status")) in {"offered", "paid", "starting", "active", "suspended"}):
                        return False
            if device_id is not None and device_id in self.reserved_lab_devices(tenant_id):
                return False
            if device_id is not None and _is_provisional(payload):
                # One provisional claim per host: a second checkout waits for
                # the first to finish or expire instead of stacking claims.
                cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
                for row in self.rows.get("leases", {}).get(str(tenant_id), {}).values():
                    created = row.get("created_at")
                    if isinstance(created, str):
                        created = datetime.fromisoformat(created)
                    if (
                        str(row.get("device_id")) == str(device_id)
                        and str(row.get("id")) != str(key)
                        and _is_provisional(row)
                        and created is not None and created > cutoff
                    ):
                        return False
            if _is_provisional(payload) and payload.get("renter_user_id") is not None:
                cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
                held = 0
                for row in self.rows.get("leases", {}).get(str(tenant_id), {}).values():
                    created = row.get("created_at")
                    if isinstance(created, str):
                        created = datetime.fromisoformat(created)
                    if (
                        str(row.get("renter_user_id")) == str(payload["renter_user_id"])
                        and str(row.get("id")) != str(key)
                        and _is_provisional(row)
                        and created is not None and created > cutoff
                    ):
                        held += 1
                if held >= PROVISIONAL_CLAIMS_PER_RENTER:
                    return False
            self.upsert("leases", tenant_id, key, payload)
            return True

    def release_provisional_claim(self, tenant_id, lease_id, expected_created_at, *, retain_receipt=False):
        with self._lease_claim_mu:
            bucket = self.rows.get("leases", {}).get(str(tenant_id), {})
            row = bucket.get(str(lease_id))
            if row is None or not _is_provisional(row) or _require_dt(row["created_at"]) != expected_created_at:
                return False
            if retain_receipt:
                row["status"] = "failed"
            else:
                del bucket[str(lease_id)]
            return True

    def expire_provisional_request_claim(self, tenant_id, lease_id, request_hash):
        from datetime import UTC, timedelta
        with self._lease_claim_mu:
            bucket = self.rows.get("leases", {}).get(str(tenant_id), {})
            row = bucket.get(str(lease_id))
            failed_request = row is not None and str(getattr(row.get("status"), "value", row.get("status"))) == "failed" and row.get("billing_record_id") is None
            if (row is None or (not failed_request and not _is_provisional(row))
                    or row.get("offer_request_sha256") != request_hash
                    or (not failed_request and _require_dt(row["created_at"]) > datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS))):
                return False
            del bucket[str(lease_id)]
            return True

    def renew_provisional_claim(self, tenant_id: uuid.UUID, lease_id: uuid.UUID, expected_created_at: datetime | None = None, renewed_at: datetime | None = None) -> bool:
        from datetime import UTC, timedelta
        now = datetime.now(UTC)
        with self._lease_claim_mu:
            row = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(lease_id))
            if row is None or not _is_provisional(row):
                return False
            created = _require_dt(row["created_at"])
            if expected_created_at is not None and created != expected_created_at:
                return False
            if created <= now - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS):
                return False
            row["created_at"] = renewed_at or now
            return True

    def has_lease_completion(self, tenant_id, lease_id):
        return any(str(row.get("lease_id")) == str(lease_id) and row.get("status") == "ended"
                   for row in self.rows.get("lease_audit", {}).get(str(tenant_id), {}).values())

    def insert_stop_once(self, tenant_id, lease_id, key, payload):
        # Shared by replicas using this session, just like the lease-row lock.
        with self._lease_claim_mu:
            for row in self.rows.get("jobs", {}).get(str(tenant_id), {}).values():
                if (str(row.get("lease_id")) == str(lease_id)
                    and str(row.get("device_id")) == str(payload["device_id"])
                    and row.get("kind") == "lease_stop"
                    and row.get("status") in ("pending", "passed")):
                    return dict(row)
            self.upsert("jobs", tenant_id, key, payload)
            return None

    def insert_pending_start_once(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Insert a pending lease_start unless one is already pending for the lease."""

        from fastapi import HTTPException
        with self._lease_claim_mu:
            lease = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(lease_id))
            if lease and not _start_payload_matches_pin(payload, lease.get("private_model"), lease.get("device_id")):
                raise HTTPException(409, "Lease model binding changed while queueing its start")
            for row in self.rows.get("jobs", {}).get(str(tenant_id), {}).values():
                if (
                    str(row.get("lease_id")) == str(lease_id)
                    and str(getattr(row.get("kind"), "value", row.get("kind"))) == "lease_start"
                    and str(getattr(row.get("status"), "value", row.get("status"))) == "pending"
                ):
                    if lease and not _start_payload_matches_pin(row, lease.get("private_model"), lease.get("device_id")):
                        row.update(status="failed", dispatch_skip_reason="private_model_attached")
                        continue
                    return dict(row)
            self.upsert("jobs", tenant_id, key, payload)
            return None

    def reserved_lab_devices(self, tenant_id: uuid.UUID) -> set[uuid.UUID]:
        from datetime import UTC
        now = datetime.now(UTC)
        result = set()
        for row in self.load_rows("model_validations", tenant_id).values():
            expires = row.get("expires_at")
            if isinstance(expires, str):
                expires = datetime.fromisoformat(expires)
            if row.get("state") == "planned" and expires is not None and expires > now:
                result.add(uuid.UUID(str(row["lab_device_id"])))
        return result

    def compare_and_set_lease(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        *,
        expect_status: str,
        status: str | None = None,
        failed_at: datetime | None = None,
        close_requested_at: datetime | None = None,
        ended_at: datetime | None = None,
        gross_cents: int | None = None,
        accounting_reconciliation: dict | None = None,
        private_open: bool = False,
        lab_free: bool = False,
        contract_live: bool = False,
        reconcile_ended: bool = False,
    ) -> bool:
        """Same predicate as the SQL ``UPDATE ... WHERE status AND failed_at IS NULL``."""

        if status is None and failed_at is None and ended_at is None and not reconcile_ended:
            return False
        activating = expect_status == "starting" and status == "active"
        starting = expect_status == "paid" and status == "starting"
        device_lock = self._device_write_mu if activating or starting else nullcontext()
        with self._lease_claim_mu, device_lock:
            row = self.rows.get("leases", {}).get(str(tenant_id), {}).get(str(lease_id))
            if row is None:
                return False
            if activating or starting:
                device = self.rows.get("devices", {}).get(str(tenant_id), {}).get(str(row.get("device_id")), {})
                if activating and device.get("reboot_required"):
                    return False
                if starting and (
                    (device.get("private_host") and not row.get("self_use"))
                    or device.get("owner_close_requested_at")
                    or (device.get("lab") and self.has_pending_catalog_lab(tenant_id, row.get("device_id")))
                ):
                    return False
            current = getattr(row.get("status"), "value", row.get("status"))
            if str(current or "") != expect_status:
                return False
            if row.get("failed_at") not in (None, ""):
                return False
            if contract_live and (row.get("contract_id") is None or _parse_dt(row.get("contract_until")) is None or _parse_dt(row.get("contract_until")) <= datetime.now(UTC)):
                return False
            if private_open and str(lease_id) in self.rows.get("revoked_tickets", {}).get(str(tenant_id), {}):
                return False
            if lab_free and row.get("device_id") not in (None, "") and uuid.UUID(str(row["device_id"])) in self.reserved_lab_devices(tenant_id):
                return False
            if reconcile_ended:
                if (expect_status != "ended" or status is not None or failed_at is not None
                    or ended_at is not None or close_requested_at is None):
                    raise ValueError("Invalid ended-lease reconciliation claim")
                if row.get("close_requested_at") not in (None, "") or _parse_dt(row.get("ended_at")) != close_requested_at:
                    return False
                row["status"] = "suspended"
                row["close_requested_at"] = close_requested_at
                row["ended_at"] = None
                return True
            if ended_at is not None:
                if row.get("ended_at") not in (None, ""):
                    return False
                if status is not None:
                    if expect_status != "suspended" or status != "ended" or row.get("close_requested_at") in (None, ""):
                        raise ValueError("Invalid window settlement finish")
                    row["status"] = status
                row["ended_at"] = ended_at
                row["gross_cents"] = gross_cents
                row["accounting_reconciliation"] = accounting_reconciliation
                from hypermesh_service.transactional_events import projected_event
                self._commit_event(projected_event("leases", row))
                return True
            if status is not None:
                row["status"] = status
            if failed_at is not None:
                row["failed_at"] = failed_at
            if close_requested_at is not None:
                row["close_requested_at"] = close_requested_at
            return True


def apply_snapshot(store: Any, rows: dict[str, Any]) -> None:
    store._hydrating = True
    try:
        for tid_s, items in rows.get("classes", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.classes.setdefault(tid, {})
            for key, payload in items.items():
                target[key] = _class_from_row(payload)
        for tid_s, items in rows.get("devices", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.devices.setdefault(tid, {})
            for key, payload in items.items():
                device = _device_from_row(payload)
                target[device.id] = device
        for tid_s, items in rows.get("catalog", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.catalog.setdefault(tid, {})
            for key, payload in items.items():
                target[key] = _catalog_from_row(payload)
        for tid_s, items in rows.get("leases", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.leases.setdefault(tid, {})
            for _key, payload in items.items():
                lease = _lease_from_row(payload)
                target[lease.id] = lease
        for tid_s, items in rows.get("lease_audit", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.lease_audit.setdefault(tid, {})
            for _key, payload in items.items():
                event = _lease_audit_from_row(payload)
                target[event.id] = event
        for tid_s, items in rows.get("jobs", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.jobs.setdefault(tid, {})
            for _key, payload in items.items():
                job = _job_from_row(payload)
                target[job.id] = job
        for tid_s, items in rows.get("tunnels", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.tunnels.setdefault(tid, {})
            for _key, payload in items.items():
                tunnel = _tunnel_from_row(payload)
                target[tunnel.id] = tunnel
        for tid_s, items in rows.get("scorecards", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.scorecards.setdefault(tid, {})
            for _key, payload in items.items():
                card = _scorecard_from_row(payload)
                target[card.id] = card
        for tid_s, items in rows.get("gateways", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.gateways.setdefault(tid, {})
            for _key, payload in items.items():
                gateway = _gateway_from_row(payload)
                target[gateway.id] = gateway
        for tid_s, items in rows.get("metrics", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.metrics.setdefault(tid, {})
            for _key, payload in items.items():
                metric = _metric_from_row(payload)
                target[metric.id] = metric
        for tid_s, items in rows.get("tickets", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.tickets.setdefault(tid, {})
            for _key, payload in items.items():
                if payload.get("status", "active") != "active":
                    continue
                ticket = _ticket_from_row(payload)
                target[ticket.lease_id] = ticket
        for tid_s, items in rows.get("revoked_tickets", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.revoked_tickets.setdefault(tid, set())
            for _key, payload in items.items():
                target.add(_parse_uuid(payload.get("lease_id") or _key))
        for tid_s, items in rows.get("site_tokens", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.site_tokens.setdefault(tid, {})
            for _key, payload in items.items():
                token = _site_token_from_row(payload)
                target[token.id] = token
        for tid_s, items in rows.get("sites", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.sites.setdefault(tid, {})
            for _key, payload in items.items():
                site = _site_from_row(payload)
                target[site.site_id] = site
        for tid_s, items in rows.get("auditor_tickets", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.auditor_tickets.setdefault(tid, {})
            for _key, payload in items.items():
                ticket = _auditor_ticket_from_row(payload)
                target[ticket.ticket_id] = ticket
        for tid_s, items in rows.get("privilege_grants", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.privilege_grants.setdefault(tid, {})
            for _key, payload in items.items():
                grant = _privilege_grant_from_row(payload)
                target[grant.grant_id] = grant
        for tid_s, items in rows.get("device_health", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.device_health.setdefault(tid, {})
            for _key, payload in items.items():
                row = _device_health_from_row(payload)
                target[row.device_id] = row
        for tid_s, items in rows.get("fleet_alerts", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.fleet_alerts.setdefault(tid, {})
            for _key, payload in items.items():
                row = _fleet_alert_from_row(payload)
                target[row.id] = row
        for tid_s, items in rows.get("fleet_health_config", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.fleet_health_config.setdefault(tid, {})
            for _key, payload in items.items():
                row = _fleet_config_from_row(payload)
                target[row.tenant_id] = row
        for tid_s, items in rows.get("pricing_pools", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_pools.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_pool_from_row(payload)
                target[row.pool_id] = row
        for tid_s, items in rows.get("pricing_rounds", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_rounds.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_round_from_row(payload)
                target[row.round_id] = row
        for tid_s, items in rows.get("pricing_pool_prices", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_pool_prices.setdefault(tid, {})
            for key, payload in items.items():
                row = _pricing_pool_price_from_row(payload)
                target[key] = row
        for tid_s, items in rows.get("pricing_orders", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_orders.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_order_from_row(payload)
                target[row.order_id] = row
        for tid_s, items in rows.get("pricing_fills", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_fills.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_fill_from_row(payload)
                target[row.id] = row
        for tid_s, items in rows.get("pricing_cost_inputs", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_cost_inputs.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_cost_from_row(payload)
                target[row.id] = row
        for tid_s, items in rows.get("pricing_alerts", {}).items():
            tid = _parse_uuid(tid_s)
            target = store.pricing_alerts.setdefault(tid, {})
            for _key, payload in items.items():
                row = _pricing_alert_from_row(payload)
                target[row.id] = row
    finally:
        store._hydrating = False


def _class_from_row(payload: dict[str, Any]) -> HardwareClass:
    data = dict(payload)
    data["id"] = data.get("id") or data.get("class_id")
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["tokens_per_sec"] = None
    return HardwareClass.model_validate(data)


def _device_from_row(payload: dict[str, Any]) -> Device:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["host_org_id"] = _parse_uuid(data["host_org_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["last_heartbeat_at"] = _parse_dt(data.get("last_heartbeat_at"))
    data["last_path_b_at"] = _parse_dt(data.get("last_path_b_at"))
    data["sell_state"] = data.get("sell_state") or "n/a"
    data["site_id"] = data.get("site_id") or None
    data["role"] = data.get("role") or "host"
    # Missing or blank host_type stays unset. No default model is assumed.
    data["host_type"] = data.get("host_type") or None
    data["lab"] = bool(data.get("lab") or False)
    if isinstance(data.get("path_a"), dict):
        data["path_a"] = PathAAttest.model_validate(data["path_a"])
    if data.get("last_thermal_c") is not None:
        data["last_thermal_c"] = float(data["last_thermal_c"])
    return Device.model_validate(data)


def devices_from_rows(rows: dict[str, Any]) -> dict[uuid.UUID, Device]:
    loaded: dict[uuid.UUID, Device] = {}
    for payload in rows.values():
        device = _device_from_row(payload)
        loaded[device.id] = device
    return loaded


def _catalog_from_row(payload: dict[str, Any]) -> CatalogEntry:
    data = dict(payload)
    data["id"] = data.get("id") or data.get("catalog_id")
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    raw_rate = data.get("tokens_per_sec")
    data["tokens_per_sec"] = float(raw_rate) if raw_rate not in (None, "") else None
    if data.get("admission_id"):
        data["admission_id"] = _parse_uuid(data["admission_id"])
    origin = data.get("origin")
    if not origin:
        data["origin"] = "seed"
    return CatalogEntry.model_validate(data)


def _lease_from_row(payload: dict[str, Any]) -> Lease:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["renter_user_id"] = _parse_uuid(data["renter_user_id"])
    if data.get("device_id"):
        data["device_id"] = _parse_uuid(data["device_id"])
    if data.get("host_org_id"):
        data["host_org_id"] = _parse_uuid(data["host_org_id"])
    if data.get("billing_record_id"):
        data["billing_record_id"] = _parse_uuid(data["billing_record_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["activated_at"] = _parse_dt(data.get("activated_at"))
    data["ended_at"] = _parse_dt(data.get("ended_at"))
    data["failed_at"] = _parse_dt(data.get("failed_at"))
    data["close_requested_at"] = _parse_dt(data.get("close_requested_at"))
    data["purpose"] = data.get("purpose") or "renter"
    if data.get("contract_id"):
        data["contract_id"] = _parse_uuid(data["contract_id"])
    usage = data.get("usage")
    if not isinstance(usage, dict):
        data["usage"] = P2Usage(
            token_count=int(data.get("token_count") or 0),
            loaded_hours=int(data.get("loaded_hours") or 0),
        )
    data["contract_until"] = _parse_dt(data.get("contract_until"))
    return Lease.model_validate(data)


def _job_from_row(payload: dict[str, Any]) -> CertJob:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["device_id"] = _parse_uuid(data["device_id"])
    if data.get("lease_id"):
        data["lease_id"] = _parse_uuid(data["lease_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["completed_at"] = _parse_dt(data.get("completed_at"))
    data["until"] = _parse_dt(data.get("until"))
    return CertJob.model_validate(data)


def _tunnel_from_row(payload: dict[str, Any]) -> Tunnel:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["lease_id"] = _parse_uuid(data["lease_id"]) if data.get("lease_id") else None
    data["device_id"] = _parse_uuid(data["device_id"])
    if data.get("assigned_gateway_id"):
        data["assigned_gateway_id"] = _parse_uuid(data["assigned_gateway_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["expires_at"] = _parse_dt(data.get("expires_at"))
    data["revoked_at"] = _parse_dt(data.get("revoked_at"))
    return Tunnel.model_validate(data)


def _scorecard_from_row(payload: dict[str, Any]) -> ScorecardRecord:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["device_id"] = _parse_uuid(data["device_id"])
    data["recorded_at"] = _require_dt(data["recorded_at"])
    return ScorecardRecord.model_validate(data)




def _gateway_from_row(payload: dict[str, Any]) -> GatewayRecord:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["role"] = data.get("role") or "gateway"
    return GatewayRecord.model_validate(data)


def _lease_audit_from_row(payload: dict[str, Any]) -> LeaseAuditEvent:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["lease_id"] = _parse_uuid(data["lease_id"])
    data["recorded_at"] = _require_dt(data["recorded_at"])
    data["reason"] = data.get("reason") or None
    return LeaseAuditEvent.model_validate(data)


def _metric_from_row(payload: dict[str, Any]) -> GatewayMetric:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["gateway_id"] = _parse_uuid(data["gateway_id"])
    if data.get("tunnel_id"):
        data["tunnel_id"] = _parse_uuid(data["tunnel_id"])
    if data.get("lease_id"):
        data["lease_id"] = _parse_uuid(data["lease_id"])
    data["recorded_at"] = _require_dt(data["recorded_at"])
    return GatewayMetric.model_validate(data)


def _privilege_grant_from_row(payload: dict[str, Any]) -> PrivilegeGrant:
    data = dict(payload)
    data["grant_schema"] = data.get("grant_schema") or data.get("schema") or "fyber.privilege_grant/v0"
    data.pop("schema", None)
    data["grant_id"] = _parse_uuid(data["grant_id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["incident_id"] = _parse_uuid(data["incident_id"])
    data["trace_id"] = _parse_uuid(data["trace_id"])
    data["requested_at"] = _require_dt(data["requested_at"])
    data["active_until"] = _parse_dt(data.get("active_until"))
    if data.get("parent_grant_id"):
        data["parent_grant_id"] = _parse_uuid(data["parent_grant_id"])
    else:
        data["parent_grant_id"] = None
    if data.get("ticket_id"):
        data["ticket_id"] = _parse_uuid(data["ticket_id"])
    else:
        data["ticket_id"] = None
    return PrivilegeGrant.model_validate(data)


def _device_health_from_row(payload: dict[str, Any]) -> DeviceHealth:
    data = dict(payload)
    data["device_id"] = _parse_uuid(data["device_id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["last_sync_at"] = _parse_dt(data.get("last_sync_at"))
    data["received_at"] = _require_dt(data["received_at"])
    data["sync_error_since"] = _parse_dt(data.get("sync_error_since"))
    return DeviceHealth.model_validate(data)


def _fleet_alert_from_row(payload: dict[str, Any]) -> FleetAlert:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["device_id"] = _parse_uuid(data["device_id"])
    data["first_seen"] = _require_dt(data["first_seen"])
    data["last_seen"] = _require_dt(data["last_seen"])
    data["resolved_at"] = _parse_dt(data.get("resolved_at"))
    return FleetAlert.model_validate(data)


def _pricing_pool_from_row(payload: dict[str, Any]) -> PricingPool:
    return PricingPool.model_validate(payload)


def _pricing_round_from_row(payload: dict[str, Any]) -> PricingRound:
    return PricingRound.model_validate(payload)


def _pricing_pool_price_from_row(payload: dict[str, Any]) -> PricingPoolPrice:
    return PricingPoolPrice.model_validate(payload)


def _pricing_order_from_row(payload: dict[str, Any]) -> PricingOrder:
    return PricingOrder.model_validate(payload)


def _pricing_fill_from_row(payload: dict[str, Any]) -> PricingFill:
    return PricingFill.model_validate(payload)


def _pricing_cost_from_row(payload: dict[str, Any]) -> PricingCostInput:
    return PricingCostInput.model_validate(payload)


def _pricing_alert_from_row(payload: dict[str, Any]) -> PricingAlert:
    return PricingAlert.model_validate(payload)


def _fleet_config_from_row(payload: dict[str, Any]) -> FleetHealthConfig:
    data = dict(payload)
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["expected_build_commit"] = data.get("expected_build_commit") or None
    return FleetHealthConfig.model_validate(data)


def _auditor_ticket_from_row(payload: dict[str, Any]) -> AuditorTicket:
    data = dict(payload)
    data["ticket_schema"] = data.get("ticket_schema") or data.get("schema") or "fyber.auditor.ticket/v0"
    data.pop("schema", None)
    data["ticket_id"] = _parse_uuid(data["ticket_id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["trace_id"] = _parse_uuid(data["trace_id"])
    data["held_call_id"] = _parse_uuid(data["held_call_id"])
    if data.get("receipt_id"):
        data["receipt_id"] = _parse_uuid(data["receipt_id"])
    else:
        data["receipt_id"] = None
    if data.get("site_acked_receipt_id"):
        data["site_acked_receipt_id"] = _parse_uuid(data["site_acked_receipt_id"])
    else:
        data["site_acked_receipt_id"] = None
    data["created_at"] = _require_dt(data["created_at"])
    data["resolved_at"] = _parse_dt(data.get("resolved_at"))
    return AuditorTicket.model_validate(data)


def _site_token_from_row(payload: dict[str, Any]) -> SiteMachineToken:
    data = dict(payload)
    data["id"] = _parse_uuid(data["id"])
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    data["created_at"] = _require_dt(data["created_at"])
    data["expires_at"] = _parse_dt(data.get("expires_at"))
    data["revoked_at"] = _parse_dt(data.get("revoked_at"))
    return SiteMachineToken.model_validate(data)


def _site_from_row(payload: dict[str, Any]) -> Site:
    data = dict(payload)
    data["tenant_id"] = _parse_uuid(data["tenant_id"])
    owner = data.get("owner_org")
    data["owner_org"] = _parse_uuid(owner) if owner not in (None, "") else None
    data["created_at"] = _require_dt(data["created_at"])
    return Site.model_validate(data)


def _ticket_from_row(payload: dict[str, Any]) -> IssuedTicket:
    data = dict(payload)
    data["lease_id"] = _parse_uuid(data["lease_id"])
    data["device_id"] = _parse_uuid(data["device_id"])
    data["assigned_gateway_id"] = _parse_uuid(data["assigned_gateway_id"])
    data["exp"] = _require_dt(data["exp"])
    data["purpose"] = data.get("purpose") or "renter"
    return IssuedTicket.model_validate(data)


def dump_for_persist(obj: Any) -> dict[str, Any]:
    payload = persist_dump(obj)
    if isinstance(obj, CertJob):
        payload["lab_binding"] = obj.lab_binding
        payload["certification_evidence"] = obj.certification_evidence
        payload["certification_policy"] = obj.certification_policy
        payload["sandbox_result"] = obj.sandbox_result
    if isinstance(obj, HardwareClass):
        payload["class_id"] = obj.id
    if isinstance(obj, CatalogEntry):
        payload["catalog_id"] = obj.id
    if isinstance(obj, Lease):
        payload["creation_intent"] = obj.creation_intent
        payload["refund_pending"] = obj.refund_pending
        payload["contract_until"] = obj.contract_until.isoformat() if obj.contract_until else None
        payload["processing_fee_policy"] = obj.processing_fee_policy
        payload["ruleset_version"] = obj.ruleset_version
        payload["throughput_map_version"] = obj.throughput_map_version
        payload["private_model"] = obj.private_model
        payload["offer_request_sha256"] = obj.offer_request_sha256
        payload["token_count"] = obj.usage.token_count
        payload["loaded_hours"] = obj.usage.loaded_hours
    return payload


def _sql_hydrate_tenant_gucs(session) -> list[str]:
    """RLS with an empty GUC only returns tenant_id IS NULL rows.

    Boot hydrate must also set the marketplace tenant (and any other tenants
    we can see) or a replica seeds a blank in-memory AGX and never observes
    enroll tokens written by another replica.
    """
    from sqlalchemy import text
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID

    gucs = ["", str(MARKETPLACE_TENANT_ID)]
    for tenant_id in session.scalars(text("SELECT tenant_id FROM service_tenants ORDER BY tenant_id")):
        value = str(tenant_id)
        if value not in gucs:
            gucs.append(value)
    return gucs


class SqlPersistSession:
    """Write-through SQLAlchemy persist. Sets RLS GUC per tenant on each write."""

    def __init__(self, session_factory, engine=None) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._pricing_round_locks: dict[tuple[str, str], tuple[Any, int, int]] = {}
        self._pricing_round_mu = threading.Lock()

    @contextmanager
    def payment_callback_lock(self, tenant_id, billing_record_id, lease_id=None):
        from sqlalchemy import and_, delete, func, or_, text, update
        from sqlalchemy.dialects.postgresql import insert
        from sqlalchemy.exc import IntegrityError
        from hypermesh_service.models import HypermeshPaymentCallbackClaim as Claim

        token = uuid.uuid4()
        # Commit and return the pool connection before nested SQL or remote I/O.
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            statement = insert(Claim).values(
                tenant_id=tenant_id, billing_record_id=billing_record_id, token=token,
                expires_at=func.now() + text("interval '180 seconds'"), closure_lease_id=lease_id,
            )
            statement = statement.on_conflict_do_update(
                index_elements=[Claim.tenant_id, Claim.billing_record_id],
                set_={
                    "token": token,
                    "expires_at": statement.excluded.expires_at,
                    "closure_lease_id": func.coalesce(Claim.closure_lease_id, statement.excluded.closure_lease_id),
                },
                where=and_(
                    Claim.expires_at <= func.now(),
                    or_(
                        Claim.closure_lease_id.is_(None),
                        statement.excluded.closure_lease_id.is_(None),
                        Claim.closure_lease_id == statement.excluded.closure_lease_id,
                    ),
                ),
            ).returning(Claim.token)
            try:
                acquired = session.scalar(statement) == token
                session.commit()
            except IntegrityError as error:
                if getattr(getattr(error.orig, "diag", None), "constraint_name", None) != "closure_callback_claim_lease":
                    raise
                # The TEST guard rejected the claim before any row was stored.
                session.rollback()
                acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                with self._session_factory() as session:
                    session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
                    # Fenced TEST requires the coordinator's exact-row permission to delete.
                    fenced = session.scalar(text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_catalog.pg_trigger
                            WHERE tgrelid = 'hypermesh_payment_callback_claims'::regclass
                              AND tgname = 'closure_source_write' AND tgenabled = 'A'
                        )
                    """))
                    if fenced:
                        release = update(Claim).values(expires_at=func.least(Claim.expires_at, func.now()))
                    else:
                        release = delete(Claim)
                    session.execute(release.where(
                        Claim.tenant_id == tenant_id, Claim.billing_record_id == billing_record_id, Claim.token == token,
                    ))
                    session.commit()

    def claim_payment_binding(self, tenant_id, billing_record_id):
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshLease
        # Serialize with the async attachment row lock, then commit the paid
        # transition before generic persistence can construct a start job.
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            lease = session.scalar(select(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id,
                HypermeshLease.billing_record_id == billing_record_id,
            ).with_for_update())
            if lease is not None and lease.status == "offered":
                lease.status = "paid"
            session.commit()

    @property
    def session_factory(self):
        """Sessions for owner tables that are not cached in the store."""

        return self._session_factory

    @property
    def engine(self):
        return self._engine

    def dispose(self) -> None:
        violation_engine = getattr(self, "_violation_lock_engine", None)
        if violation_engine is not None:
            violation_engine.dispose()
        if self._engine is not None:
            self._engine.dispose()

    @classmethod
    def from_url(cls, url: str) -> SqlPersistSession:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        sync = url.replace("postgresql+asyncpg://", "postgresql+psycopg://")
        if sync.startswith("postgresql://") and "+" not in sync.split("://", 1)[0]:
            sync = "postgresql+psycopg://" + sync.split("postgresql://", 1)[1]
        engine = create_engine(sync, pool_pre_ping=True)
        return cls(sessionmaker(engine, expire_on_commit=False), engine)

    @contextmanager
    def tunnel_allocation_lock(self, tenant_id: uuid.UUID):
        from sqlalchemy import text

        a, b = tunnel_lock_keys(tenant_id)
        # Dedicated transaction owns the lock while write-through operations use
        # their normal sessions. Transaction end also releases it on failure.
        with self._session_factory() as session:
            try:
                acquired = session.execute(text(
                    "SELECT pg_try_advisory_xact_lock(:a, :b)"
                ), {"a": a, "b": b}).scalar_one()
                if not acquired:
                    raise ValueError("WireGuard allocation busy; retry")
                yield
            finally:
                session.rollback()

    def snapshot(self) -> dict[str, Any]:
        memory = MemoryPersistSession()
        self._copy_sql_into(memory)
        return memory.snapshot()

    def hydrate(self, store: Any) -> None:
        memory = MemoryPersistSession()
        self._copy_sql_into(memory)
        memory.hydrate(store)

    def _copy_sql_into(self, memory: MemoryPersistSession) -> None:
        from sqlalchemy import select, text

        from hypermesh_service.models import (
            HypermeshAuditorTicket,
            HypermeshCatalogEntry,
            HypermeshDevice,
            HypermeshHardwareClass,
            HypermeshJob,
            HypermeshLease,
            HypermeshLeaseAudit,
            HypermeshScorecard,
            HypermeshRevokedTicket,
            HypermeshGateway,
            HypermeshGatewayMetric,
            HypermeshPrivilegeGrant,
            HypermeshSite,
            HypermeshSiteToken,
            HypermeshTicket,
            HypermeshTunnel,
            HypermeshDeviceHealth,
            HypermeshFleetAlert,
            HypermeshFleetHealthConfig,
            HypermeshPricingPool,
            HypermeshPricingRound,
            HypermeshPoolPrice,
            HypermeshPricingOrder,
            HypermeshPricingFill,
            HypermeshPricingCostInput,
            HypermeshPricingAlert,
        )

        mapping = (
            ("classes", HypermeshHardwareClass, "class_id"),
            ("devices", HypermeshDevice, "id"),
            ("catalog", HypermeshCatalogEntry, "catalog_id"),
            ("leases", HypermeshLease, "id"),
            ("lease_audit", HypermeshLeaseAudit, "id"),
            ("jobs", HypermeshJob, "id"),
            ("tunnels", HypermeshTunnel, "id"),
            ("scorecards", HypermeshScorecard, "id"),
            ("gateways", HypermeshGateway, "id"),
            ("metrics", HypermeshGatewayMetric, "id"),
            ("tickets", HypermeshTicket, "lease_id"),
            ("revoked_tickets", HypermeshRevokedTicket, "lease_id"),
            ("site_tokens", HypermeshSiteToken, "id"),
            ("sites", HypermeshSite, "site_id"),
            ("auditor_tickets", HypermeshAuditorTicket, "ticket_id"),
            ("privilege_grants", HypermeshPrivilegeGrant, "grant_id"),
            ("device_health", HypermeshDeviceHealth, "device_id"),
            ("fleet_alerts", HypermeshFleetAlert, "id"),
            ("fleet_health_config", HypermeshFleetHealthConfig, "tenant_id"),
            ("pricing_pools", HypermeshPricingPool, "pool_id"),
            ("pricing_rounds", HypermeshPricingRound, "round_id"),
            ("pricing_pool_prices", HypermeshPoolPrice, "round_id"),
            ("pricing_orders", HypermeshPricingOrder, "order_id"),
            ("pricing_fills", HypermeshPricingFill, "id"),
            ("pricing_cost_inputs", HypermeshPricingCostInput, "id"),
            ("pricing_alerts", HypermeshPricingAlert, "id"),
        )
        with self._session_factory() as session:
            for tenant_guc in _sql_hydrate_tenant_gucs(session):
                session.execute(
                    text(OWNER_TENANT_SQL),
                    {"tid": tenant_guc},
                )
                for table, model, key_attr in mapping:
                    # Scope explicitly as well as through RLS: privileged maintenance
                    # connections must not reload every tenant for every GUC.
                    tenant_filter = (model.tenant_id == uuid.UUID(tenant_guc)
                                     if tenant_guc else model.tenant_id.is_(None))
                    rows = session.execute(select(model).where(tenant_filter)).scalars().all()
                    for row in rows:
                        bucket = memory.rows[table].setdefault(str(row.tenant_id), {})
                        bucket[str(_row_key(table, row, key_attr))] = _read_sql_payload(table, row)

    def upsert_heartbeat(self, device: dict[str, Any], health: dict[str, Any] | None) -> None:
        self._upsert("devices", uuid.UUID(str(device["tenant_id"])), device, health, heartbeat=True)

    def upsert(self, table: str, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]) -> None:
        self._upsert(table, tenant_id, payload)

    def _upsert(self, table, tenant_id, payload, health=None, *, heartbeat=False):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        from hypermesh_service.models import (
            HypermeshAuditorTicket,
            HypermeshCatalogEntry,
            HypermeshDevice,
            HypermeshHardwareClass,
            HypermeshJob,
            HypermeshLease,
            HypermeshLeaseAudit,
            HypermeshScorecard,
            HypermeshRevokedTicket,
            HypermeshGateway,
            HypermeshGatewayMetric,
            HypermeshPrivilegeGrant,
            HypermeshSite,
            HypermeshSiteToken,
            HypermeshTicket,
            HypermeshTunnel,
            HypermeshDeviceHealth,
            HypermeshFleetAlert,
            HypermeshFleetHealthConfig,
            HypermeshPricingPool,
            HypermeshPricingRound,
            HypermeshPoolPrice,
            HypermeshPricingOrder,
            HypermeshPricingFill,
            HypermeshPricingCostInput,
            HypermeshPricingAlert,
        )

        model = {
            "classes": HypermeshHardwareClass,
            "devices": HypermeshDevice,
            "catalog": HypermeshCatalogEntry,
            "leases": HypermeshLease,
            "lease_audit": HypermeshLeaseAudit,
            "jobs": HypermeshJob,
            "tunnels": HypermeshTunnel,
            "scorecards": HypermeshScorecard,
            "gateways": HypermeshGateway,
            "metrics": HypermeshGatewayMetric,
            "tickets": HypermeshTicket,
            "revoked_tickets": HypermeshRevokedTicket,
            "site_tokens": HypermeshSiteToken,
            "sites": HypermeshSite,
            "auditor_tickets": HypermeshAuditorTicket,
            "privilege_grants": HypermeshPrivilegeGrant,
            "device_health": HypermeshDeviceHealth,
            "fleet_alerts": HypermeshFleetAlert,
            "fleet_health_config": HypermeshFleetHealthConfig,
            "pricing_pools": HypermeshPricingPool,
            "pricing_rounds": HypermeshPricingRound,
            "pricing_pool_prices": HypermeshPoolPrice,
            "pricing_orders": HypermeshPricingOrder,
            "pricing_fills": HypermeshPricingFill,
            "pricing_cost_inputs": HypermeshPricingCostInput,
            "pricing_alerts": HypermeshPricingAlert,
        }[table]
        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row(table, body)
        if table == "leases":
            # Only the private placement transaction may set this immutable pin.
            # A stale replica's ordinary lifecycle write cannot clear or retarget it.
            row_data.pop("private_model", None)
        with self._session_factory() as session:
            # Synchronous write-through calls can share an API loop with the
            # transaction holding a row lock. Bound the wait so that loop can
            # resume and the owning transaction can commit or roll back.
            session.execute(text("SET LOCAL lock_timeout = '500ms'"))
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            if table == "leases":
                # Late correction is terminal money authority. A failure/close
                # replica may still hold an older lease while awaiting payment;
                # it must not merge that snapshot over the corrected row.
                lease = session.execute(
                    text("SELECT id FROM hypermesh_leases "
                         "WHERE tenant_id=:tid AND id=:lid FOR UPDATE"),
                    {"tid": tenant_id, "lid": row_data["id"]},
                ).first()
                if lease is not None and session.execute(
                    text("SELECT 1 FROM hypermesh_lease_audit WHERE tenant_id=:tid "
                         "AND lease_id=:lid AND reason LIKE 'late_refund:%' LIMIT 1"),
                    {"tid": tenant_id, "lid": row_data["id"]},
                ).first() is not None:
                    from fastapi import HTTPException

                    raise HTTPException(409, "A corrected lease cannot be overwritten")
            try:
                if heartbeat:
                    from sqlalchemy import update

                    # Check enrollment under the same row lock as the write. A delayed
                    # heartbeat must never recreate a retired device or its credential.
                    row_data["last_heartbeat_at"] = _parse_dt(row_data["last_heartbeat_at"])
                    result = session.execute(update(HypermeshDevice).where(
                        HypermeshDevice.tenant_id == tenant_id,
                        HypermeshDevice.id == row_data["id"],
                        HypermeshDevice.enrolled.is_(True),
                        HypermeshDevice.archived_at.is_(None),
                        HypermeshDevice.device_secret_hash == row_data["device_secret_hash"],
                        HypermeshDevice.credential_prefix == row_data["credential_prefix"],
                    ).values(**{field: row_data[field] for field in HEARTBEAT_FIELDS}).returning(HypermeshDevice.id))
                    _require_current_device(result.scalar_one_or_none())
                elif table == "devices":
                    # Never copy authority from an ordinary device snapshot.
                    # An omitted attribute is not dirty on an existing merged
                    # row, even if designation commits after merge's SELECT.
                    from sqlalchemy import inspect
                    initial_lab = row_data.pop("lab", False)
                    row_data.pop("required_certification_protocol", None)
                    row_data.pop("reboot_required", None)
                    row_data.pop("owner_close_requested_at", None)
                    device = session.merge(model(**row_data))
                    if inspect(device).pending:
                        device.lab = initial_lab
                else:
                    session.merge(model(**row_data))
                if table == "leases":
                    session.flush()
                    from hypermesh_service.lease_outcomes import enqueue_lease_outcome
                    enqueue_lease_outcome(session, tenant_id, row_data['id'])
                session.flush()
                from hypermesh_service.transactional_events import enqueue_projection_event
                enqueue_projection_event(session,table,body)
                if health is not None:
                    session.merge(HypermeshDeviceHealth(**_sql_row("device_health", health)))
                    session.flush()
                    enqueue_projection_event(session, "device_health", health)
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                original = exc.orig
                constraint = getattr(getattr(original, "diag", None), "constraint_name", None)
                if table == "devices" and constraint == "uq_hm_devices_wg_key":
                    raise WireGuardKeyConflict() from None
                raise

    def known_tenant_ids(self) -> list[uuid.UUID]:
        """Persisted tenants, the same list boot hydrate uses.

        Request headers never add to it, so a timer that walks it does a
        bounded amount of work.
        """

        with self._session_factory() as session:
            gucs = _sql_hydrate_tenant_gucs(session)
        found: list[uuid.UUID] = []
        for value in gucs:
            if not value:
                continue
            try:
                found.append(uuid.UUID(value))
            except ValueError:
                continue
        return found

    def load_lease_row(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> dict[str, Any] | None:
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshLease

        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL),
                            {"tid": str(tenant_id)})
            row = session.scalar(select(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id))
            return {column.key: getattr(row, column.key) for column in row.__table__.columns} if row is not None else None

    def load_lease_rows_with_status(
        self, tenant_id: uuid.UUID, statuses: frozenset[str]
    ) -> dict[str, dict[str, Any]]:
        """Only lease rows in ``statuses``, filtered in SQL. Same shape as ``load_rows``."""

        from sqlalchemy import select, text

        from hypermesh_service.models import HypermeshLease

        if not statuses:
            return {}
        memory = MemoryPersistSession()
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            rows = (
                session.execute(
                    select(HypermeshLease).where(
                        HypermeshLease.tenant_id == tenant_id,
                        HypermeshLease.status.in_(sorted(statuses)),
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                payload = {c.key: getattr(row, c.key) for c in row.__table__.columns}
                memory.upsert("leases", row.tenant_id, _row_key("leases", row, "id"), payload)
        return memory.load_rows("leases", tenant_id)

    def compare_and_set_job_result(self, tenant_id: uuid.UUID, job_id: uuid.UUID, updates: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        from sqlalchemy import select, text, update
        from hypermesh_service.models import HypermeshJob
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            conditions = []
            if "certification_evidence" in updates:
                conditions.append(HypermeshJob.certification_evidence.is_(None))
            won = session.execute(update(HypermeshJob).where(*conditions,
                HypermeshJob.tenant_id == tenant_id, HypermeshJob.id == job_id,
                HypermeshJob.status == "pending",
            ).values(**updates).returning(HypermeshJob.id)).scalar_one_or_none() is not None
            row = session.scalar(select(HypermeshJob).where(HypermeshJob.tenant_id == tenant_id, HypermeshJob.id == job_id).execution_options(populate_existing=True))
            payload = {column.key: getattr(row, column.key) for column in row.__table__.columns} if row is not None else None
            if won and updates.get("status") == "passed":
                from hypermesh_service.benchmark_matrix import publish
                publish(session, row)
            session.commit()
            return won, payload

    def set_reboot_hold(self, tenant_id, device_id, held):
        from sqlalchemy import text, update
        from hypermesh_service.models import HypermeshDevice
        with self._session_factory() as session, session.begin():
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            session.execute(update(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
            ).values(reboot_required=held))

    def host_privacy(self, tenant_id, device_id, owner_org, private=None):
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshDevice
        with self._session_factory() as session, session.begin():
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            query = select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
                HypermeshDevice.host_org_id == owner_org, HypermeshDevice.archived_at.is_(None),
            )
            device = session.scalar(query if private is None else query.with_for_update())
            if device is None:
                return None
            if private is not None:
                device.private_host = private
            return device.private_host

    def set_selling_hold(self, tenant_id, device_id, authority, held):
        if authority not in ("admin", "leaser"):
            raise ValueError("Unknown selling authority")
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshDevice
        with self._session_factory() as session, session.begin():
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            device = session.scalar(select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
            ).with_for_update())
            if device is None:
                return None
            setattr(device, authority + "_selling_hold", held)
            return {"admin": device.admin_selling_hold, "leaser": device.leaser_selling_hold}

    def reserve_lab_jobs(self, tenant_id, device_id, jobs):
        from sqlalchemy import and_, func, or_, select, text
        from hypermesh_service.models import HypermeshDevice, HypermeshJob, HypermeshLease, HypermeshModelValidation

        with self._session_factory() as session, session.begin():
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            device = session.scalar(select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
            ).with_for_update())
            if (device is None or not _can_assign_lab(device)
                    or device.observed_environment_hash != jobs[-1].get("environment_hash")):
                return False
            if session.scalar(self._claimed_benchmarks(tenant_id, device_id).limit(1)) is not None:
                return False
            if session.scalar(select(HypermeshModelValidation.id).where(
                HypermeshModelValidation.tenant_id == tenant_id,
                HypermeshModelValidation.lab_device_id == device_id,
                HypermeshModelValidation.state == "planned",
                HypermeshModelValidation.expires_at > func.now(),
            ).limit(1)) is not None:
                return False
            if session.scalar(select(HypermeshJob.id).where(
                HypermeshJob.tenant_id == tenant_id, HypermeshJob.device_id == device_id,
                HypermeshJob.status == "pending",
            ).limit(1)) is not None:
                return False
            lease = HypermeshLease
            if session.scalar(select(lease.id).where(
                lease.tenant_id == tenant_id, lease.device_id == device_id,
                or_(
                    lease.status.in_(("paid", "starting", "active", "suspended")),
                    and_(lease.status == "offered", lease.billing_record_id.is_(None),
                         lease.created_at > func.now() - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)),
                ),
            ).limit(1)) is not None:
                return False
            session.add_all(HypermeshJob(**_sql_row("jobs", job)) for job in jobs)
            return True

    @staticmethod
    def _claimed_benchmarks(tenant_id, device_id=None):
        from sqlalchemy import func, select
        from hypermesh_service.models import HypermeshLease, HypermeshOnboardingRun

        row = HypermeshOnboardingRun
        query = select(row.device_id).where(
            row.tenant_id == tenant_id,
            row.state == "planned",
            row.expires_at > func.now(),
            # Manual certification starts at plan time, without an agent claim.
            row.reserves_host(),
        )
        from hypermesh_service.fleet_benchmarks import claim_query

        managed = claim_query(tenant_id, func.now())
        leases = select(HypermeshLease.device_id).where(
            HypermeshLease.tenant_id == tenant_id,
            HypermeshLease.self_use.is_(True),
            HypermeshLease.creation_intent["fleet_benchmark"].is_not(None),
            HypermeshLease.status.in_(("paid", "starting", "active", "suspended")),
            HypermeshLease.device_id.is_not(None),
        )
        if device_id is not None:
            from hypermesh_service.models import HypermeshJob

            query = query.where(row.device_id == device_id)
            managed = managed.where(HypermeshJob.device_id == device_id)
            leases = leases.where(HypermeshLease.device_id == device_id)
        from sqlalchemy import union_all

        return union_all(query, managed, leases)

    def insert_lease_unless_lab_reserved(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID | None, key: object, payload: dict[str, Any], *, expected_created_at: datetime | None = None, recover_created_at: datetime | None = None
    ) -> bool:
        from datetime import timedelta

        from sqlalchemy import func, select, text
        from hypermesh_service.models import HypermeshDevice, HypermeshLease, HypermeshModelValidation
        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row("leases", body)
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            if device_id is not None:
                # Validation placement locks this row before it looks for live
                # work and commits its reservation, so one of the two wins.
                locked = session.scalar(select(HypermeshDevice).where(
                    HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
                ).with_for_update())
                if session.scalar(self._claimed_benchmarks(tenant_id, device_id).limit(1)) is not None:
                    return False
                if locked and locked.private_host and not payload.get("self_use"):
                    return False
                if locked and (locked.reboot_required or placement_blocked(locked) or not locked.enrolled):
                    return False
                if locked and locked.lab and session.scalar(pending_catalog_lab_jobs(tenant_id, device_id)) is not None:
                    return False
                if payload.get('accounting_backend') and session.scalar(select(HypermeshLease.id).where(
                        HypermeshLease.tenant_id==tenant_id, HypermeshLease.device_id==device_id,
                        HypermeshLease.id!=key, HypermeshLease.status.in_(['paid','starting','active','suspended'])).limit(1)):
                    return False
                if payload.get("self_use") or payload.get("ruleset_version") == "test-marketplace-delegation/v1":
                    device = session.get(HypermeshDevice, device_id)
                    if (device is None or not device.enrolled or str(device.host_org_id) != str(row_data["host_org_id"])
                            or session.scalar(select(HypermeshLease.id).where(
                                HypermeshLease.tenant_id == tenant_id, HypermeshLease.device_id == device_id,
                                HypermeshLease.id != key,
                                HypermeshLease.status.in_(["offered", "paid", "starting", "active", "suspended"]),
                            ).limit(1)) is not None):
                        session.rollback()
                        return False
                if session.scalar(select(HypermeshModelValidation.id).where(
                    HypermeshModelValidation.tenant_id == tenant_id,
                    HypermeshModelValidation.lab_device_id == device_id,
                    HypermeshModelValidation.state == "planned",
                    HypermeshModelValidation.expires_at > func.now(),
                ).limit(1)) is not None:
                    session.rollback()
                    return False
                if _is_provisional(payload) and session.scalar(select(HypermeshLease.id).where(
                    HypermeshLease.tenant_id == tenant_id,
                    HypermeshLease.device_id == device_id,
                    HypermeshLease.status == "offered",
                    HypermeshLease.billing_record_id.is_(None),
                    HypermeshLease.id != key,
                    HypermeshLease.created_at > func.now() - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS),
                ).limit(1)) is not None:
                    # One provisional claim per host at a time.
                    session.rollback()
                    return False
            if _is_provisional(payload) and payload.get("renter_user_id") is not None:
                # Count and insert under a renter-scoped lock, taken after the
                # device row lock, so replicas cannot each see room for one more.
                renter = str(payload["renter_user_id"])
                session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": f"hm-claims:{tenant_id}:{renter}"},
                )
                held = session.scalar(select(func.count()).select_from(HypermeshLease).where(
                    HypermeshLease.tenant_id == tenant_id,
                    HypermeshLease.renter_user_id == row_data["renter_user_id"],
                    HypermeshLease.status == "offered",
                    HypermeshLease.billing_record_id.is_(None),
                    HypermeshLease.id != key,
                    HypermeshLease.created_at > func.now() - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS),
                ))
                if (held or 0) >= PROVISIONAL_CLAIMS_PER_RENTER:
                    session.rollback()
                    return False
            if recover_created_at is not None:
                from sqlalchemy import and_, or_, update
                if not payload.get("offer_request_sha256"):
                    session.rollback()
                    return False
                updates = {k: v for k, v in row_data.items() if k not in {
                    "id", "tenant_id", "ruleset_version", "throughput_map_version", "processing_fee_policy"}}
                won = session.execute(update(HypermeshLease).where(
                    HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == key,
                    HypermeshLease.billing_record_id.is_(None),
                    HypermeshLease.created_at == recover_created_at,
                    HypermeshLease.offer_request_sha256 == payload["offer_request_sha256"],
                    or_(HypermeshLease.status == "failed", and_(
                        HypermeshLease.status == "offered",
                        HypermeshLease.created_at <= func.now() - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS))),
                ).values(**updates).returning(HypermeshLease.id)).scalar_one_or_none() is not None
                session.commit()
                return won
            if expected_created_at is None and _is_provisional(payload) and session.get(HypermeshLease, key) is not None:
                session.rollback()
                return False
            if expected_created_at is not None:
                from sqlalchemy import update
                won = session.execute(update(HypermeshLease).where(
                    HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == key,
                    HypermeshLease.status == "offered", HypermeshLease.billing_record_id.is_(None),
                    HypermeshLease.created_at == expected_created_at,
                ).values(**{k: v for k, v in row_data.items() if k not in {"id", "tenant_id"}}).returning(HypermeshLease.id)).scalar_one_or_none() is not None
                session.commit()
                return won
            if payload.get("ruleset_version") == "test-marketplace-delegation/v1":
                # Never resurrect an expired grant or change devices on a concurrent retry.
                from sqlalchemy.dialects.postgresql import insert
                won = session.scalar(insert(HypermeshLease).values(**row_data)
                                     .on_conflict_do_nothing().returning(HypermeshLease.id))
                session.commit()
                return won is not None
            session.merge(HypermeshLease(**row_data))
            session.commit()
            return True

    def release_provisional_claim(self, tenant_id, lease_id, expected_created_at, *, retain_receipt=False):
        from sqlalchemy import delete, text, update
        from hypermesh_service.models import HypermeshLease
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            statement = update(HypermeshLease).values(status="failed") if retain_receipt else delete(HypermeshLease)
            won = session.execute(statement.where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
                HypermeshLease.status == "offered", HypermeshLease.billing_record_id.is_(None),
                HypermeshLease.created_at == expected_created_at,
            ).returning(HypermeshLease.id)).scalar_one_or_none() is not None
            session.commit()
            return won

    def expire_provisional_request_claim(self, tenant_id, lease_id, request_hash):
        from datetime import UTC, timedelta
        from sqlalchemy import and_, delete, or_, text
        from hypermesh_service.models import HypermeshLease
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            won = session.execute(delete(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
                HypermeshLease.billing_record_id.is_(None),
                HypermeshLease.offer_request_sha256 == request_hash,
                or_(HypermeshLease.status == "failed", and_(
                    HypermeshLease.status == "offered",
                    HypermeshLease.created_at <= datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS))),
            ).returning(HypermeshLease.id)).scalar_one_or_none() is not None
            session.commit()
            return won

    def renew_provisional_claim(self, tenant_id: uuid.UUID, lease_id: uuid.UUID, expected_created_at: datetime | None = None, renewed_at: datetime | None = None) -> bool:
        from datetime import UTC, timedelta
        from sqlalchemy import text, update
        from hypermesh_service.models import HypermeshLease
        now = datetime.now(UTC)
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            won = session.execute(update(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
                HypermeshLease.status == "offered", HypermeshLease.billing_record_id.is_(None),
                HypermeshLease.created_at > now - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS),
                *([HypermeshLease.created_at == expected_created_at] if expected_created_at is not None else []),
            ).values(created_at=renewed_at or now).returning(HypermeshLease.id)).scalar_one_or_none() is not None
            session.commit()
            return won

    def has_lease_completion(self, tenant_id, lease_id):
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshLeaseAudit
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            return session.scalar(select(HypermeshLeaseAudit.id).where(
                HypermeshLeaseAudit.tenant_id == tenant_id,
                HypermeshLeaseAudit.lease_id == lease_id,
                HypermeshLeaseAudit.status == "ended",
            ).limit(1)) is not None

    def insert_stop_once(self, tenant_id, lease_id, key, payload):
        from fastapi import HTTPException
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshJob, HypermeshLease
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            lease = session.scalar(select(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
            ).with_for_update())
            if lease is None or str(lease.device_id) != str(payload["device_id"]):
                raise HTTPException(409, "Lease host changed while queueing its stop")
            existing = session.scalar(select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant_id, HypermeshJob.lease_id == lease_id,
                HypermeshJob.device_id == lease.device_id, HypermeshJob.kind == "lease_stop",
                HypermeshJob.status.in_(("pending", "passed")),
            ).order_by(HypermeshJob.created_at).limit(1))
            if existing is not None:
                result = {c.key: getattr(existing, c.key) for c in existing.__table__.columns}
                session.commit()
                return result
            session.add(HypermeshJob(**_sql_row("jobs", dict(payload))))
            session.commit()
            return None

    def insert_pending_start_once(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        from fastapi import HTTPException
        from sqlalchemy import select, text
        from hypermesh_service.models import HypermeshJob, HypermeshLease
        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row("jobs", body)
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            # Every writer of this lease's start serializes on its row, so the
            # existence check and the insert cannot interleave across replicas.
            lease = session.scalar(select(HypermeshLease).where(
                HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id,
            ).with_for_update())
            if lease is None or not _start_payload_matches_pin(payload, lease.private_model, lease.device_id):
                raise HTTPException(409, "Lease model binding changed while queueing its start")
            pending = list(session.scalars(select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant_id, HypermeshJob.lease_id == lease_id,
                HypermeshJob.kind == "lease_start", HypermeshJob.status == "pending",
            )))
            for candidate in pending:
                data = {c.key: getattr(candidate, c.key) for c in candidate.__table__.columns}
                if not _start_payload_matches_pin(data, lease.private_model, lease.device_id):
                    candidate.status = "failed"
                    candidate.dispatch_skip_reason = "private_model_attached"
            session.flush()
            existing = session.scalar(select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant_id, HypermeshJob.lease_id == lease_id,
                HypermeshJob.kind == "lease_start", HypermeshJob.status == "pending",
            ).limit(1))
            if existing is not None:
                found = {c.key: getattr(existing, c.key) for c in existing.__table__.columns}
                session.commit()
                return found
            session.merge(HypermeshJob(**row_data))
            session.commit()
            return None

    def reserved_lab_devices(self, tenant_id: uuid.UUID) -> set[uuid.UUID]:
        from sqlalchemy import func, select, text
        from hypermesh_service.models import HypermeshModelValidation
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            return set(session.scalars(self._claimed_benchmarks(tenant_id))) | set(session.scalars(select(HypermeshModelValidation.lab_device_id).where(
                HypermeshModelValidation.tenant_id == tenant_id,
                HypermeshModelValidation.state == "planned",
                HypermeshModelValidation.expires_at > func.now(),
            )))

    def compare_and_set_lease(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        *,
        expect_status: str,
        status: str | None = None,
        failed_at: datetime | None = None,
        close_requested_at: datetime | None = None,
        ended_at: datetime | None = None,
        gross_cents: int | None = None,
        accounting_reconciliation: dict | None = None,
        private_open: bool = False,
        lab_free: bool = False,
        contract_live: bool = False,
        reconcile_ended: bool = False,
    ) -> bool:
        """Conditional update. Empty ``RETURNING`` means another writer won."""

        from sqlalchemy import text

        if reconcile_ended:
            if (expect_status != "ended" or status is not None or failed_at is not None
                or ended_at is not None or close_requested_at is None):
                raise ValueError("Invalid ended-lease reconciliation claim")
            sql = RECONCILE_ENDED_LEASE_SQL
        elif status is None and failed_at is None and ended_at is None:
            return False
        elif ended_at is not None:
            if failed_at is not None or close_requested_at is not None or (
                status is not None and (expect_status != "suspended" or status != "ended")
            ):
                raise ValueError("Invalid window settlement finish")
            sql = FINISH_LEASE_CLOSE_SQL
        elif close_requested_at is not None:
            if status is None or failed_at is not None:
                raise ValueError("close_requested_at is only set with a status claim")
            sql = CLAIM_LEASE_STATUS_AND_CLOSE_SQL
        elif status is not None and failed_at is not None:
            sql = CLAIM_LEASE_STATUS_AND_FAILED_AT_SQL
        elif failed_at is not None:
            sql = CLAIM_LEASE_FAILED_AT_SQL
        else:
            sql = CLAIM_LEASE_STATUS_SQL
        params: dict[str, Any] = {
            "id": lease_id,
            "tenant_id": tenant_id,
            "expect_status": expect_status,
        }
        if status is not None:
            params["status"] = status
        if failed_at is not None:
            params["failed_at"] = failed_at
        if close_requested_at is not None:
            params["close_requested_at"] = close_requested_at
        if ended_at is not None:
            params["status"] = status
            params["ended_at"] = ended_at
            params["gross_cents"] = gross_cents
            params["accounting_reconciliation"] = json.dumps(accounting_reconciliation) if accounting_reconciliation is not None else None
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            starting = expect_status == "paid" and status == "starting"
            activating = expect_status == "starting" and status == "active"
            if starting or activating:
                # Host closure, lease starts and heartbeat changes serialize
                # on this device row. A start already claimed may activate.
                host = session.execute(text("""
                    SELECT device.private_host, lease.self_use, device.reboot_required, device.owner_close_requested_at, device.enrolled, device.lab, device.id
                    FROM hypermesh_devices AS device
                    JOIN hypermesh_leases AS lease
                      ON lease.tenant_id = device.tenant_id AND lease.device_id = device.id
                    WHERE lease.id = :id AND lease.tenant_id = :tenant_id
                    FOR UPDATE OF device
                """), {"id": lease_id, "tenant_id": tenant_id}).one_or_none()
                if host is not None and (
                    (activating and host.reboot_required)
                    or (starting and ((host.private_host and not host.self_use)
                        or host.owner_close_requested_at is not None or not host.enrolled
                        or (host.lab and session.scalar(pending_catalog_lab_jobs(tenant_id, host.id)) is not None)))
                ):
                    return False
            if private_open or contract_live:
                # Lifecycle closure locks the lease row before inserting its
                # revocation. Taking the same lock first and reading the
                # revocation in a later statement means activation either runs
                # before closure (which then stops the active lease) or sees it.
                session.execute(
                    text("SELECT 1 FROM hypermesh_leases WHERE id = :id AND tenant_id = :tenant_id FOR UPDATE"),
                    {"id": lease_id, "tenant_id": tenant_id},
                )
            if private_open:
                revoked = session.execute(
                    text("SELECT 1 FROM hypermesh_revoked_tickets WHERE lease_id = :id AND tenant_id = :tenant_id"),
                    {"id": lease_id, "tenant_id": tenant_id},
                ).first()
                if revoked is not None:
                    session.commit()
                    return False
            if lab_free:
                # Same device-row lock validation placement takes: either the
                # reservation is committed and seen here, or this transition
                # commits first and the validation then sees a paid lease.
                from sqlalchemy import func, select

                from hypermesh_service.models import HypermeshDevice, HypermeshLease, HypermeshModelValidation

                device_id = session.scalar(select(HypermeshLease.device_id).where(
                    HypermeshLease.tenant_id == tenant_id, HypermeshLease.id == lease_id))
                if device_id is not None:
                    session.scalar(select(HypermeshDevice.id).where(
                        HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
                    ).with_for_update())
                    if session.scalar(self._claimed_benchmarks(tenant_id, device_id).limit(1)) is not None:
                        return False
                    if session.scalar(select(HypermeshModelValidation.id).where(
                        HypermeshModelValidation.tenant_id == tenant_id,
                        HypermeshModelValidation.lab_device_id == device_id,
                        HypermeshModelValidation.state == "planned",
                        HypermeshModelValidation.expires_at > func.now(),
                    ).limit(1)) is not None:
                        session.rollback()
                        return False
            if contract_live:
                # Evaluate against database wall time after taking the row lock.
                # A wait on another writer must not use a pre-lock deadline check.
                before, after = sql.rsplit("RETURNING", 1)
                sql = before + " AND contract_id IS NOT NULL AND contract_until > clock_timestamp() RETURNING" + after
            found = session.execute(text(sql), params).first()
            if found is not None:
                from hypermesh_service.lease_outcomes import enqueue_lease_outcome
                enqueue_lease_outcome(session, tenant_id, lease_id)
                from hypermesh_service.transactional_events import enqueue_current_lease
                enqueue_current_lease(session,tenant_id,lease_id)
            session.commit()
            return found is not None

    def _lock_engine(self):
        if self._engine is not None:
            return self._engine
        factory = self._session_factory
        bind = getattr(factory, "kw", {}).get("bind") or getattr(factory, "bind", None)
        if bind is None:
            raise RuntimeError("pricing round lock requires a SQLAlchemy engine")
        return bind

    def try_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> bool:
        """Hold ``pg_try_advisory_lock`` on one connection until release.

        ``Session.commit()`` returns the connection to the pool, so a later
        unlock can run on a different backend and the lock is never released.
        This checkout stays open for the whole round. Release closes it after
        a successful unlock. A failed unlock invalidates it so the pool never
        receives a connection that may still hold the lock.
        """

        from sqlalchemy import text

        key = (str(tenant_id), round_id)
        with self._pricing_round_mu:
            if key in self._pricing_round_locks:
                return False
            k1, k2 = pricing_round_lock_keys(tenant_id, round_id)
            conn = self._lock_engine().connect()
            try:
                got = conn.execute(
                    text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                    {"k1": k1, "k2": k2},
                ).scalar()
                # Commit ends the transaction. The session-level lock stays
                # on this connection.
                conn.commit()
            except Exception:
                conn.close()
                raise
            if not got:
                conn.close()
                return False
            self._pricing_round_locks[key] = (conn, k1, k2)
            return True

    def release_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> None:
        """Unlock on the connection that took the lock.

        ``pg_advisory_unlock`` false or an exception means this backend may
        still hold the session lock. ``invalidate()`` drops it instead of
        ``close()``, which would return it to the pool.
        """

        from sqlalchemy import text

        with self._pricing_round_mu:
            held = self._pricing_round_locks.pop((str(tenant_id), round_id), None)
        if held is None:
            return
        conn, k1, k2 = held
        try:
            unlocked = conn.execute(
                text("SELECT pg_advisory_unlock(:k1, :k2)"),
                {"k1": k1, "k2": k2},
            ).scalar()
        except Exception:
            logger.warning(
                "pricing round advisory unlock failed for %s; discarding the connection",
                round_id,
                exc_info=True,
            )
            conn.invalidate()
            return
        if not unlocked:
            logger.warning(
                "pricing round advisory unlock returned false for %s; discarding the connection",
                round_id,
            )
            conn.invalidate()
            return
        try:
            conn.commit()
        except Exception:
            logger.warning(
                "pricing round advisory unlock commit failed for %s; discarding the connection",
                round_id,
                exc_info=True,
            )
            conn.invalidate()
            return
        conn.close()

    def insert_pricing_round_once(
        self, tenant_id: uuid.UUID, key: object, payload: dict[str, Any]
    ) -> bool:
        """``INSERT … ON CONFLICT DO NOTHING`` on round_id and the idempotency unique key.

        A lost race returns False and does not update ``lottery_seed_commit``.
        """

        from sqlalchemy import text
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from hypermesh_service.models import HypermeshPricingRound

        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        body.setdefault("round_id", str(key))
        row_data = _sql_row("pricing_rounds", body)
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            stmt = (
                pg_insert(HypermeshPricingRound)
                .values(**row_data)
                .on_conflict_do_nothing()
                .returning(HypermeshPricingRound.round_id)
            )
            inserted = session.execute(stmt).scalar_one_or_none()
            session.commit()
            return inserted is not None

    def assign_site_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID, revoked_at: datetime
    ) -> int:
        """Set the owner and revoke the site's live tokens in one transaction.

        The site row is locked first, so overlapping assignments run one after
        the other. A reader sees either the old owner with its tokens live, or
        the new owner with them revoked.
        """

        from sqlalchemy import select, text, update

        from hypermesh_service.models import HypermeshSite, HypermeshSiteToken

        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            session.execute(
                select(HypermeshSite.site_id)
                .where(HypermeshSite.tenant_id == tenant_id, HypermeshSite.site_id == site_id)
                .with_for_update()
            ).one()
            session.execute(
                update(HypermeshSite)
                .where(HypermeshSite.tenant_id == tenant_id, HypermeshSite.site_id == site_id)
                .values(owner_org=owner_org)
            )
            result = session.execute(
                update(HypermeshSiteToken)
                .where(
                    HypermeshSiteToken.tenant_id == tenant_id,
                    HypermeshSiteToken.site_id == site_id,
                    HypermeshSiteToken.revoked_at.is_(None),
                )
                .values(revoked_at=revoked_at)
            )
            session.commit()
            return int(result.rowcount or 0)

    def insert_site_token_if_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID | None, payload: dict[str, Any]
    ) -> bool:
        """Insert a site token only while the site's owner is still owner_org.

        owner_org None means the site must still have no owner. Holds a share lock on the site row until the insert commits, so it
        cannot interleave with assign_site_owner: either the token commits
        first and the assignment revokes it, or the assignment commits first
        and this sees the new owner and inserts nothing.
        """

        from sqlalchemy import select, text
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from hypermesh_service.models import HypermeshSite, HypermeshSiteToken

        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row("site_tokens", body)
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            owner = session.execute(
                select(HypermeshSite.owner_org)
                .where(HypermeshSite.tenant_id == tenant_id, HypermeshSite.site_id == site_id)
                .with_for_update(read=True)
            ).first()
            if owner is None or owner[0] != owner_org:
                session.rollback()
                return False
            session.execute(pg_insert(HypermeshSiteToken).values(**row_data))
            session.commit()
            return True

    def bind_device_site_if_owner(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID, site_id: str, owner_org: uuid.UUID
    ) -> bool:
        """Set a device's site_id only while owner_org still owns the site.

        Holds a share lock on the site row until the update commits, the same
        way as insert_site_token_if_owner, so a bind and an owner change run
        one after the other and a refused bind writes nothing.
        """

        from sqlalchemy import select, text, update

        from hypermesh_service.models import HypermeshDevice, HypermeshSite

        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            owner = session.execute(
                select(HypermeshSite.owner_org)
                .where(HypermeshSite.tenant_id == tenant_id, HypermeshSite.site_id == site_id)
                .with_for_update(read=True)
            ).first()
            if owner is None or owner[0] != owner_org:
                session.rollback()
                return False
            result = session.execute(
                update(HypermeshDevice)
                .where(
                    HypermeshDevice.tenant_id == tenant_id,
                    HypermeshDevice.id == device_id,
                    HypermeshDevice.host_org_id == owner_org,
                )
                .values(site_id=site_id)
            )
            if not result.rowcount:
                session.rollback()
                return False
            session.commit()
            return True

    def record_token_attempt(self, tenant, lease, attempt, document, *, final):
        import json
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        args = {"tenant": tenant, "lease": lease, "attempt": attempt, "doc": json.dumps(document)}
        where = "tenant_id=:tenant AND lease_id=:lease AND attempt_id=:attempt"
        with self._session_factory() as session, session.begin():
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant)})
            if not final:
                session.execute(text("""
                    INSERT INTO hypermesh_token_attempts (tenant_id,lease_id,attempt_id,reservation)
                    SELECT tenant_id,id,:attempt,CAST(:doc AS jsonb) FROM
                      (SELECT tenant_id,id FROM hypermesh_leases WHERE tenant_id=:tenant AND id=:lease
                       AND kind='p2_loaded_model' AND status='active' AND failed_at IS NULL FOR SHARE) live
                    ON CONFLICT DO NOTHING"""), args)
            else:
                try:
                    with session.begin_nested():
                        session.execute(text(f"""UPDATE hypermesh_token_attempts SET receipt=CAST(:doc AS jsonb)
                            WHERE {where} AND receipt IS NULL AND reservation->>'recipe'=:recipe
                            AND reservation->>'model'=:model
                            AND (reservation->>'model_revision' IS NULL
                                 OR reservation->>'model_revision'=CAST(:doc AS jsonb)->>'model_revision')"""), args | {k: document[k] for k in ("model", "recipe")})
                except IntegrityError as exc:
                    if getattr(exc.orig, "sqlstate", None) == "23505":
                        return None
                    raise
            row = session.execute(text(f"SELECT reservation,receipt FROM hypermesh_token_attempts WHERE {where}"), args).first()
            return row if row and row[int(final)] == document else None

    def admit_meter_batch(self, tenant_id, lease_id, **values):
        from sqlalchemy import text
        from hypermesh_service.meter_admission import admit_sql
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {'tid':str(tenant_id)})
            result=admit_sql(session,tenant_id,lease_id,**values)
            session.commit()
            return result

    def record_pending_meter(self, tenant_id, lease_id, **reading):
        from sqlalchemy import text
        from hypermesh_service.meter_forwarding import record_pending
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {'tid':str(tenant_id)})
            result=record_pending(session,tenant_id,lease_id,**reading)
            session.commit()
            return result

    def finish_meter(self, tenant_id, lease_id, sender):
        from sqlalchemy import text
        from hypermesh_service.meter_forwarding import finish_sql
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {'tid':str(tenant_id)})
            result=finish_sql(session,tenant_id,lease_id,sender)
            session.commit()
            return result

    def record_meter_reading(self, tenant_id, lease_id, *, meter, quantity, batch_id):
        from sqlalchemy import text
        from hypermesh_service.meter_readings import record_sql
        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {'tid':str(tenant_id)})
            result = record_sql(session, tenant_id, lease_id, meter=meter,
                                quantity=quantity, batch_id=batch_id)
            session.commit()
            return result

    def add_lease_usage(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, *, tokens: int, loaded_hours: int
    ) -> tuple[int, int] | None:
        """Increment usage only while active with no recorded failure.

        Returns the stored counters from ``RETURNING``, or None if refused.
        """

        from sqlalchemy import text

        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            found = session.execute(
                text(ADD_LEASE_USAGE_SQL),
                {
                    "id": lease_id,
                    "tenant_id": tenant_id,
                    "tokens": tokens,
                    "loaded_hours": loaded_hours,
                },
            ).first()
            session.commit()
            if found is None:
                return None
            return int(found[0]), int(found[1])

    def insert_job_if_site_token_live(
        self, tenant_id: uuid.UUID, token_id: uuid.UUID, payload: dict[str, Any], now: datetime
    ) -> bool:
        """Insert a job only while the site token is neither revoked nor expired.

        Holds a share lock on the token row until the insert commits. A
        revocation (including the one assign_site_owner performs) updates that
        row, so it either waits for this insert or commits first, and then
        this sees revoked_at and inserts nothing.
        """

        from sqlalchemy import select, text
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from hypermesh_service.models import HypermeshJob, HypermeshSiteToken

        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row("jobs", body)
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            token = session.execute(
                select(HypermeshSiteToken.revoked_at, HypermeshSiteToken.expires_at)
                .where(HypermeshSiteToken.tenant_id == tenant_id, HypermeshSiteToken.id == token_id)
                .with_for_update(read=True)
            ).first()
            if (
                token is None
                or token.revoked_at is not None
                or (token.expires_at is not None and token.expires_at <= now)
            ):
                session.rollback()
                return False
            session.execute(pg_insert(HypermeshJob).values(**row_data))
            session.commit()
            return True

    def load_site_token_by_hash(self, secret_hash: str) -> dict[str, Any] | None:
        """The persisted site-token row for this hash, in any tenant.

        One indexed query on the unique hash. Row-level security normally
        hides rows outside the selected tenant; the ``site_token_lookup_by_hash``
        SELECT policy (hypermesh_0056) also shows the single row whose hash
        equals ``app.site_token_hash``, which is set for this transaction
        only. A missing hash is None. A database error propagates.
        """

        from sqlalchemy import select, text

        from hypermesh_service.models import HypermeshSiteToken

        with self._session_factory() as session:
            session.execute(
                text("SELECT set_config('app.site_token_hash', :hash, true)"),
                {"hash": secret_hash},
            )
            found = (
                session.execute(
                    select(HypermeshSiteToken).where(HypermeshSiteToken.secret_hash == secret_hash)
                )
                .scalars()
                .one_or_none()
            )
            if found is None:
                return None
            return {column.key: getattr(found, column.key) for column in found.__table__.columns}

    def insert_site_once(self, tenant_id: uuid.UUID, payload: dict[str, Any]) -> bool:
        """``INSERT … ON CONFLICT DO NOTHING``: a concurrent creator's owner wins."""

        from sqlalchemy import text
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from hypermesh_service.models import HypermeshSite

        body = dict(payload)
        body.setdefault("tenant_id", tenant_id)
        row_data = _sql_row("sites", body)
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            stmt = (
                pg_insert(HypermeshSite)
                .values(**row_data)
                .on_conflict_do_nothing()
                .returning(HypermeshSite.site_id)
            )
            inserted = session.execute(stmt).scalar_one_or_none()
            session.commit()
            return inserted is not None

    def load_rows(self, table: str, tenant_id: uuid.UUID, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        from sqlalchemy import text

        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            return self._read_table(session, table, tenant_id, strict)

    def renter_for_gateway_lease(self, tenant_id, gateway_id, lease_id):
        from sqlalchemy import select, text

        from hypermesh_service.models import HypermeshLease as Lease, HypermeshTicket as Ticket

        with self._session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {"tid": str(tenant_id)})
            return session.scalar(
                select(Lease.renter_user_id)
                .join(Ticket, (Ticket.tenant_id == Lease.tenant_id) & (Ticket.lease_id == Lease.id))
                .where(
                    Lease.tenant_id == tenant_id, Lease.id == lease_id,
                    Ticket.assigned_gateway_id == gateway_id, Ticket.status == "active",
                )
            )

    def load_rows_snapshot(
        self, tables: tuple[str, ...], tenant_id: uuid.UUID
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Read several tables from one repeatable-read snapshot (strict)."""

        from sqlalchemy import text

        with self._session_factory() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            return {table: self._read_table(session, table, tenant_id, True) for table in tables}

    def _read_table(self, session, table: str, tenant_id: uuid.UUID, strict: bool) -> dict[str, dict[str, Any]]:
        from sqlalchemy import select, text

        from hypermesh_service.models import (
            HypermeshAuditorTicket,
            HypermeshCatalogEntry,
            HypermeshDevice,
            HypermeshHardwareClass,
            HypermeshJob,
            HypermeshLease,
            HypermeshLeaseAudit,
            HypermeshScorecard,
            HypermeshRevokedTicket,
            HypermeshGateway,
            HypermeshGatewayMetric,
            HypermeshPrivilegeGrant,
            HypermeshSite,
            HypermeshSiteToken,
            HypermeshTicket,
            HypermeshTunnel,
            HypermeshDeviceHealth,
            HypermeshFleetAlert,
            HypermeshFleetHealthConfig,
            HypermeshPricingPool,
            HypermeshPricingRound,
            HypermeshPoolPrice,
            HypermeshPricingOrder,
            HypermeshPricingFill,
            HypermeshPricingCostInput,
            HypermeshPricingAlert,
        )

        model, key_attr = {
            "classes": (HypermeshHardwareClass, "class_id"),
            "devices": (HypermeshDevice, "id"),
            "catalog": (HypermeshCatalogEntry, "catalog_id"),
            "leases": (HypermeshLease, "id"),
            "lease_audit": (HypermeshLeaseAudit, "id"),
            "jobs": (HypermeshJob, "id"),
            "tunnels": (HypermeshTunnel, "id"),
            "scorecards": (HypermeshScorecard, "id"),
            "gateways": (HypermeshGateway, "id"),
            "metrics": (HypermeshGatewayMetric, "id"),
            "tickets": (HypermeshTicket, "lease_id"),
            "revoked_tickets": (HypermeshRevokedTicket, "lease_id"),
            "site_tokens": (HypermeshSiteToken, "id"),
            "sites": (HypermeshSite, "site_id"),
            "auditor_tickets": (HypermeshAuditorTicket, "ticket_id"),
            "privilege_grants": (HypermeshPrivilegeGrant, "grant_id"),
            "device_health": (HypermeshDeviceHealth, "device_id"),
            "fleet_alerts": (HypermeshFleetAlert, "id"),
            "fleet_health_config": (HypermeshFleetHealthConfig, "tenant_id"),
            "pricing_pools": (HypermeshPricingPool, "pool_id"),
            "pricing_rounds": (HypermeshPricingRound, "round_id"),
            "pricing_pool_prices": (HypermeshPoolPrice, "round_id"),
            "pricing_orders": (HypermeshPricingOrder, "order_id"),
            "pricing_fills": (HypermeshPricingFill, "id"),
            "pricing_cost_inputs": (HypermeshPricingCostInput, "id"),
            "pricing_alerts": (HypermeshPricingAlert, "id"),
        }[table]
        try:
            rows = session.execute(select(model).where(model.tenant_id == tenant_id)).scalars().all()
        except Exception:
            # Public pricing must distinguish an empty pool from an unreadable
            # alert/round table. Keep legacy callers' fallback unchanged.
            if strict:
                raise
            return {}
        return {str(_row_key(table, row, key_attr)): _read_sql_payload(table, row) for row in rows}


    def delete(self, table: str, tenant_id: uuid.UUID, key: object) -> None:
        from sqlalchemy import text

        from hypermesh_service.models import (
            HypermeshAuditorTicket,
            HypermeshCatalogEntry,
            HypermeshDevice,
            HypermeshHardwareClass,
            HypermeshJob,
            HypermeshLease,
            HypermeshLeaseAudit,
            HypermeshScorecard,
            HypermeshRevokedTicket,
            HypermeshGateway,
            HypermeshGatewayMetric,
            HypermeshPrivilegeGrant,
            HypermeshSite,
            HypermeshSiteToken,
            HypermeshTicket,
            HypermeshTunnel,
            HypermeshDeviceHealth,
            HypermeshFleetAlert,
            HypermeshFleetHealthConfig,
            HypermeshPricingPool,
            HypermeshPricingRound,
            HypermeshPoolPrice,
            HypermeshPricingOrder,
            HypermeshPricingFill,
            HypermeshPricingCostInput,
            HypermeshPricingAlert,
        )

        model = {
            "classes": HypermeshHardwareClass,
            "devices": HypermeshDevice,
            "catalog": HypermeshCatalogEntry,
            "leases": HypermeshLease,
            "lease_audit": HypermeshLeaseAudit,
            "jobs": HypermeshJob,
            "tunnels": HypermeshTunnel,
            "scorecards": HypermeshScorecard,
            "gateways": HypermeshGateway,
            "metrics": HypermeshGatewayMetric,
            "tickets": HypermeshTicket,
            "revoked_tickets": HypermeshRevokedTicket,
            "site_tokens": HypermeshSiteToken,
            "sites": HypermeshSite,
            "auditor_tickets": HypermeshAuditorTicket,
            "privilege_grants": HypermeshPrivilegeGrant,
            "device_health": HypermeshDeviceHealth,
            "fleet_alerts": HypermeshFleetAlert,
            "fleet_health_config": HypermeshFleetHealthConfig,
            "pricing_pools": HypermeshPricingPool,
            "pricing_rounds": HypermeshPricingRound,
            "pricing_pool_prices": HypermeshPoolPrice,
            "pricing_orders": HypermeshPricingOrder,
            "pricing_fills": HypermeshPricingFill,
            "pricing_cost_inputs": HypermeshPricingCostInput,
            "pricing_alerts": HypermeshPricingAlert,
        }[table]
        if table in {"classes", "catalog"}:
            pk = uuid.uuid5(uuid.UUID(str(tenant_id)), str(key))
        elif table == "pricing_pool_prices":
            round_id, pool_id = str(key).split("|", 1)
            pk = (round_id, pool_id)
        elif table in {"pricing_pools", "pricing_rounds", "pricing_orders"}:
            pk = str(key)
        elif table == "sites":
            pk = (tenant_id, str(key))
        else:
            pk = _parse_uuid(key)
        with self._session_factory() as session:
            session.execute(
                text(OWNER_TENANT_SQL),
                {"tid": str(tenant_id)},
            )
            row = session.get(model, pk)
            if row is not None:
                session.delete(row)
                session.commit()


def _sql_row(table: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = dict(payload)
    if table == "tunnels":
        data["revoked_at"] = _parse_dt(data.get("revoked_at"))
    if table == "jobs":
        data["result_effects_completed_at"] = _parse_dt(data.get("result_effects_completed_at"))
    if table == "classes":
        data["class_id"] = data.get("class_id") or data["id"]
        data.pop("tokens_per_sec", None)
        data.pop("id", None)
        data["id"] = data.get("orm_id") or uuid.uuid5(uuid.UUID(str(data["tenant_id"])), data["class_id"])
    if table == "catalog":
        data["catalog_id"] = data.get("catalog_id") or data["id"]
        data.pop("id", None)
        data["id"] = data.get("orm_id") or uuid.uuid5(uuid.UUID(str(data["tenant_id"])), data["catalog_id"])
    if table == "devices":
        data["environment_changed_at"] = _parse_dt(data.get("environment_changed_at"))
        data["sell_state"] = data.get("sell_state") or "n/a"
        data["site_id"] = data.get("site_id") or None
        data["role"] = data.get("role") or "host"
        data["host_type"] = data.get("host_type") or "model"
        data["lab"] = bool(data.get("lab") or False)
    if table == "leases":
        data["contract_until"] = _parse_dt(data.get("contract_until"))
        usage = data.get("usage") or {}
        data["token_count"] = usage.get("token_count", data.get("token_count") or 0)
        data["loaded_hours"] = usage.get("loaded_hours", data.get("loaded_hours") or 0)
        data["purpose"] = data.get("purpose") or "renter"
        data.pop("usage", None)
    allowed = {
        "classes": {
            "id",
            "tenant_id",
            "class_id",
            "vendor",
            "sku",
            "module",
            "memory_gb",
            "public_sku",
            "path_b_suite_id",
            "hourly_rate_cents",
            "advertised_envelope",
        },
        "devices": {
            "environment_changed_at",
            "observed_environment_hash",
            "certified_environment_hash",
            "id",
            "tenant_id",
            "class_id",
            "host_org_id",
            "serial",
            "host_name",
            "archived_at",
            "path_a",
            "path_b_state",
            "loaded_instance_state",
            "loaded_catalog_id",
            "enroll_token_hash",
            "enroll_token_used_hash",
            "enroll_token_prefix",
            "device_secret_hash",
            "credential_prefix",
            "enrolled",
            "last_heartbeat_at",
            "last_path_b_at",
            "last_image_hash",
            "last_loaded_model_hash",
            "last_uptime_s",
            "last_thermal_c",
            "usdc_pubkey",
            "wg_public_key",
            "created_at",
            "sell_state",
            "site_id",
            "role",
            "host_type",
            "lab",
            "required_certification_protocol",
            "hardware_shape_signature",
        },
        "catalog": {
            "id",
            "tenant_id",
            "catalog_id",
            "artifact_name",
            "class_id",
            "file_hash",
            "image_ref",
            "quant",
            "format",
            "runtime",
            "advertised_context",
            "onboarding_source_ref",
            "certified",
            "tokens_per_sec",
            "per_1k_token_cents",
            "loaded_hour_min_cents",
            "origin",
            "admission_id",
            "size_bytes",
        },
        "leases": {
            "creation_intent", "refund_pending", "payment_currency",
            "processing_fee_policy",
            "offer_request_sha256",
            "protection_requirements",
            "protection_policy_version",
            "private_model",
            "id",
            "tenant_id",
            "kind",
            "status",
            "renter_user_id",
            "renter_organization_id",
            "class_id",
            "catalog_id",
            "device_id",
            "host_org_id",
            "reserved_hours",
            "accounting_ref", "accounting_quantity", "accounting_expires_at", "accounting_backend", "accounting_reconciliation",
            "billing_record_id",
            "gross_cents",
            "payment_amount_atoms",
            "payment_test_credit_available",
            "token_count",
            "loaded_hours",
            "created_at",
            "self_use",
            "activated_at",
            "ended_at",
            "failed_at",
            "close_requested_at",
            "purpose",
            "contract_id",
            "contract_until",
            "ruleset_version",
            "throughput_map_version",
        },
        "lease_audit": {
            "id",
            "tenant_id",
            "lease_id",
            "status",
            "kind",
            "class_id",
            "catalog_id",
            "recorded_at",
            "reason",
        },
        "jobs": {
            "certification_evidence",
            "certification_policy",
            "sandbox_result",
            "lab_binding",
            "result_effects_completed_at",
            "environment_hash",
            "id",
            "tenant_id",
            "device_id",
            "suite_id",
            "kind",
            "status",
            "created_at",
            "completed_at",
            "image_hash",
            "lease_id",
            "catalog_id",
            "image_ref",
            "source_ref",
            "file_hash",
            "size_bytes",
            "runtime",
            "ticket",
            "until",
            "sell_state",
            "dispatch_skip_reason",
        },
        "tunnels": {
            "id",
            "tenant_id",
            "lease_id",
            "device_id",
            "assigned_gateway_id",
            "status",
            "endpoint",
            "server_public_key",
            "server_private_key",
            "peer_public_key",
            "peer_private_key",
            "allowed_ips",
            "client_address",
            "ack_applied",
            "created_at",
            "expires_at",
            "revoked_at",
            "revoked_by",
            "revoke_reason",
        },
        "scorecards": {
            "certification_job_id",
            "environment_hash",
            "id",
            "tenant_id",
            "device_id",
            "catalog_id",
            "class_id",
            "serial",
            "image_hash",
            "runtime",
            "prompt_pack",
            "image_ref",
            "host_version",
            "source_repo",
            "source_commit",
            "source_path",
            "content_sha256",
            "sample_ms",
            "decode_tok_s",
            "sustained",
            "thermal_c",
            "recorded_at",
        },
        "gateways": {
            "wg_public_key",
            "id",
            "tenant_id",
            "name",
            "secret_hash",
            "credential_prefix",
            "role",
            "created_at",
        },
        "metrics": {
            "id",
            "tenant_id",
            "gateway_id",
            "tunnel_id",
            "lease_id",
            "bytes_in",
            "bytes_out",
            "handshake_count",
            "recorded_at",
        },
        "tickets": {
            "lease_id",
            "tenant_id",
            "device_id",
            "assigned_gateway_id",
            "client_address",
            "status",
            "exp",
            "ticket",
            "purpose",
        },
        "revoked_tickets": {
            "lease_id",
            "tenant_id",
        },
        "site_tokens": {
            "id",
            "tenant_id",
            "site_id",
            "secret_hash",
            "credential_prefix",
            "name",
            "created_by_sub",
            "created_at",
            "expires_at",
            "revoked_at",
        },
        "sites": {
            "tenant_id",
            "site_id",
            "owner_org",
            "created_at",
        },
        "auditor_tickets": {
            "ticket_id",
            "tenant_id",
            "site_id",
            "ticket_schema",
            "trace_id",
            "receipt_id",
            "held_call_id",
            "reason_code",
            "severity",
            "text_redacted",
            "display",
            "status",
            "resolution",
            "resolved_by",
            "resolved_at",
            "patch",
            "notes_redacted",
            "site_acked_receipt_id",
            "created_at",
        },
        "privilege_grants": {
            "grant_id",
            "tenant_id",
            "site_id",
            "grant_schema",
            "incident_id",
            "trace_id",
            "requested_at",
            "requested_by",
            "reason_redacted",
            "asks",
            "rails_profile_requested",
            "ttl_s_requested",
            "blast_radius",
            "status",
            "resolution",
            "active_until",
            "parent_grant_id",
            "ticket_id",
            "integrity",
            "idempotency_key",
        },
        "device_health": {
            "device_id",
            "tenant_id",
            "tunnel_state",
            "last_sync_at",
            "last_sync_error_class",
            "last_sync_http_status",
            "handshake_age_s",
            "wg_pid",
            "wg_port",
            "lease_container_count",
            "build_commit",
            "certification_protocols",
            "build_version",
            "build_number",
            "build_channel",
            "disk_free_bytes",
            "model_cache_evictable_bytes",
            "model_cache_available_bytes",
            "model_cache_hashes",
            "received_at",
            "sync_error_since",
        },
        "fleet_alerts": {
            "id",
            "tenant_id",
            "device_id",
            "kind",
            "state",
            "first_seen",
            "last_seen",
            "resolved_at",
            "detail",
        },
        "fleet_health_config": {
            "tenant_id",
            "heartbeat_stale_s",
            "handshake_stale_s",
            "sync_fail_s",
            "expected_build_commit",
        },
        "pricing_pools": {
            "pool_id",
            "tenant_id",
            "class_id",
            "region",
            "kind",
            "created_at",
        },
        "pricing_rounds": {
            "round_id",
            "tenant_id",
            "round_start",
            "round_type",
            "ruleset_version",
            "engine_version",
            "degraded",
            "request_hash",
            "idempotency_key",
            "lottery_seed_commit",
            "lottery_seed",
            "created_at",
        },
        "pricing_pool_prices": {
            "round_id",
            "pool_id",
            "tenant_id",
            "base_cents",
            "next_base_cents",
            "floor_cents",
            "reserve_cents",
            "cap_cents",
            "utilization",
            "demand_hours",
            "supply_hours",
            "supply_clamped",
            "reserve_source",
            "rationed",
            "boost_active",
            "boost_multiple",
            "at_cap",
            "at_floor",
            "scarce",
            "org_cap_applied",
            "degraded",
            "ruleset_version",
            "boost",
            "next_ema_cents",
            "trailing_state",
            "supply_tiers",
        },
        "pricing_orders": {
            "order_id",
            "tenant_id",
            "org_id",
            "pool_id",
            "rungs",
            "tip_cents",
            "hours",
            "pain",
            "status",
            "prepay_ref",
            "created_at",
        },
        "pricing_fills": {
            "id",
            "tenant_id",
            "round_id",
            "order_id",
            "pool_id",
            "org_id",
            "rung_index",
            "hours",
            "device_id",
            "lease_id",
            "pay_cents",
            "total_cents",
            "tip_cents",
            "lock_until",
            "ruleset_version",
            "engine_version",
        },
        "pricing_cost_inputs": {
            "id",
            "tenant_id",
            "device_id",
            "class_id",
            "capex_cents",
            "loaded_kw",
            "tariff_cents_per_kwh",
            "overhead",
            "residual",
            "host_margin",
            "processor_pct",
            "processor_fixed_cents",
            "expected_hours_per_txn",
            "source",
            "effective_from",
        },
        "pricing_alerts": {
            "id",
            "tenant_id",
            "pool_id",
            "device_id",
            "kind",
            "state",
            "first_seen",
            "last_seen",
            "resolved_at",
            "detail",
        },
    }[table]
    out = {k: data.get(k) for k in allowed}
    if table == "devices" and isinstance(out.get("path_a"), dict) is False and hasattr(out.get("path_a"), "model_dump"):
        out["path_a"] = out["path_a"].model_dump()
    if table in {"tickets", "revoked_tickets"}:
        for field in ("lease_id", "tenant_id", "device_id", "assigned_gateway_id"):
            if out.get(field) is not None:
                out[field] = _parse_uuid(out[field])
        if table == "tickets":
            out["exp"] = _require_dt(out["exp"])
            out["purpose"] = out.get("purpose") or "renter"
    if table == "site_tokens":
        out["id"] = _parse_uuid(out["id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["created_at"] = _require_dt(out["created_at"])
        out["expires_at"] = _parse_dt(out.get("expires_at"))
        out["revoked_at"] = _parse_dt(out.get("revoked_at"))
    if table == "sites":
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["owner_org"] = _parse_uuid(out["owner_org"]) if out.get("owner_org") else None
        out["created_at"] = _require_dt(out["created_at"])
    if table == "auditor_tickets":
        out["ticket_schema"] = data.get("schema") or data.get("ticket_schema") or "fyber.auditor.ticket/v0"
        out["ticket_id"] = _parse_uuid(out["ticket_id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["trace_id"] = _parse_uuid(out["trace_id"])
        out["held_call_id"] = _parse_uuid(out["held_call_id"])
        out["receipt_id"] = _parse_uuid(out["receipt_id"]) if out.get("receipt_id") else None
        out["site_acked_receipt_id"] = (
            _parse_uuid(out["site_acked_receipt_id"]) if out.get("site_acked_receipt_id") else None
        )
        out["created_at"] = _require_dt(out["created_at"])
        out["resolved_at"] = _parse_dt(out.get("resolved_at"))
        if hasattr(out.get("display"), "model_dump"):
            out["display"] = out["display"].model_dump()
    if table == "privilege_grants":
        out["grant_schema"] = data.get("schema") or data.get("grant_schema") or "fyber.privilege_grant/v0"
        out["grant_id"] = _parse_uuid(out["grant_id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["incident_id"] = _parse_uuid(out["incident_id"])
        out["trace_id"] = _parse_uuid(out["trace_id"])
        out["requested_at"] = _require_dt(out["requested_at"])
        out["active_until"] = _parse_dt(out.get("active_until"))
        out["parent_grant_id"] = _parse_uuid(out["parent_grant_id"]) if out.get("parent_grant_id") else None
        out["ticket_id"] = _parse_uuid(out["ticket_id"]) if out.get("ticket_id") else None
        out["idempotency_key"] = data.get("idempotency_key") or None
        for field in ("requested_by", "asks", "resolution", "integrity"):
            value = out.get(field)
            if hasattr(value, "model_dump"):
                out[field] = value.model_dump(mode="json")
            elif isinstance(value, list):
                out[field] = [
                    item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in value
                ]
    if table == "scorecards":
        out["certification_job_id"] = _parse_uuid(out["certification_job_id"]) if out.get("certification_job_id") else None
        out["id"] = _parse_uuid(out["id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["device_id"] = _parse_uuid(out["device_id"])
        out["recorded_at"] = _require_dt(out["recorded_at"])
        out["sustained"] = bool(out.get("sustained") or False)
    if table == "lease_audit":
        out["id"] = _parse_uuid(out["id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["lease_id"] = _parse_uuid(out["lease_id"])
        out["recorded_at"] = _require_dt(out["recorded_at"])
        out["reason"] = out.get("reason") or None
        out["catalog_id"] = out.get("catalog_id") or None
    if table == "device_health":
        out["device_id"] = _parse_uuid(out["device_id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["last_sync_at"] = _parse_dt(out.get("last_sync_at"))
        out["received_at"] = _require_dt(out["received_at"])
        out["sync_error_since"] = _parse_dt(out.get("sync_error_since"))
    if table == "fleet_alerts":
        out["id"] = _parse_uuid(out["id"])
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["device_id"] = _parse_uuid(out["device_id"])
        out["first_seen"] = _require_dt(out["first_seen"])
        out["last_seen"] = _require_dt(out["last_seen"])
        out["resolved_at"] = _parse_dt(out.get("resolved_at"))
        out["detail"] = out.get("detail") or None
    if table == "fleet_health_config":
        out["tenant_id"] = _parse_uuid(out["tenant_id"])
        out["heartbeat_stale_s"] = int(out.get("heartbeat_stale_s") or 180)
        out["handshake_stale_s"] = int(out.get("handshake_stale_s") or 300)
        out["sync_fail_s"] = int(out.get("sync_fail_s") or 300)
        out["expected_build_commit"] = out.get("expected_build_commit") or None
    _coerce_pricing_row(table, out)
    return out


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _coerce_pricing_row(table: str, out: dict[str, Any]) -> None:
    uuid_fields = {
        "pricing_pools": ("tenant_id",),
        "pricing_rounds": ("tenant_id",),
        "pricing_pool_prices": ("tenant_id",),
        "pricing_orders": ("tenant_id",),
        "pricing_fills": ("id", "tenant_id", "device_id", "lease_id"),
        "pricing_cost_inputs": ("id", "tenant_id", "device_id"),
        "pricing_alerts": ("id", "tenant_id", "device_id"),
    }.get(table)
    if uuid_fields is None:
        return
    for field in uuid_fields:
        if out.get(field) not in (None, ""):
            out[field] = _parse_uuid(out[field])
        else:
            out[field] = None
    required_dt = {
        "pricing_pools": ("created_at",),
        "pricing_rounds": ("round_start", "created_at"),
        "pricing_orders": ("created_at",),
        "pricing_fills": ("lock_until",),
        "pricing_cost_inputs": ("effective_from",),
        "pricing_alerts": ("first_seen", "last_seen"),
    }.get(table, ())
    for field in required_dt:
        out[field] = _require_dt(out[field])
    if table == "pricing_alerts":
        out["resolved_at"] = _parse_dt(out.get("resolved_at"))
        out["detail"] = out.get("detail") or None
        out["pool_id"] = out.get("pool_id") or None
    decimal_fields = {
        "pricing_pool_prices": (
            "utilization",
            "demand_hours",
            "supply_hours",
            "boost_multiple",
        ),
        "pricing_orders": ("hours",),
        "pricing_fills": ("hours",),
        "pricing_cost_inputs": (
            "loaded_kw",
            "overhead",
            "residual",
            "host_margin",
            "processor_pct",
            "expected_hours_per_txn",
        ),
    }.get(table, ())
    for field in decimal_fields:
        out[field] = _decimal_or_none(out.get(field))
    if table == "pricing_rounds":
        out["lottery_seed"] = out.get("lottery_seed") or None
        out["degraded"] = bool(out["degraded"])
    if table == "pricing_orders":
        out["prepay_ref"] = out.get("prepay_ref") or None
        out["pain"] = out.get("pain") or None


def resolve_persist(
    enable_sql: bool, database_url: str | None = None,
) -> PersistSession:
    url = database_url if database_url is not None else os.environ.get("DATABASE_URL", "")
    dummy = "localhost:1" in url or not url
    if enable_sql and url and not dummy:
        try:
            persist = SqlPersistSession.from_url(url)
            logger.info("hypermesh persist: SqlPersistSession")
            return persist
        except Exception:
            # Never fall back to memory when a real database is configured:
            # enrollments written to memory are lost on the next restart.
            logger.exception("hypermesh persist: SQL init failed; refusing to start without the database")
            raise
    if enable_sql:
        logger.warning(
            "hypermesh persist: MemoryPersistSession (DATABASE_URL missing or dummy). "
            "Mint on one replica will 401 enroll on another."
        )
    return MemoryPersistSession()
