"""Tenant-scoped Hypermesh store with write-through persist.

A new store on the same persist session reloads classes, catalog, devices,
leases, jobs, tunnels, gateways, tickets, metrics, site tokens,
fyber.auditor tickets, fyber.privilege_grant rows, and pricing rounds.

Device reads also reload from persist so a token minted on replica A is
visible to enroll on replica B that shares the same SQL (or test) session.
A site token missing from this process is loaded by its hash the same way.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from hypermesh_service.auditor import AuditorTicket, ticket_upsert_key
from hypermesh_service.privilege_grant import PrivilegeGrant, grant_natural_key, propose_natural_key
from hypermesh_service.domain.models import (
    AgentHealth,
    CERT_JOB_KINDS,
    CatalogEntry,
    CertJob,
    Device,
    DeviceHealth,
    FleetAlert,
    FleetHealthConfig,
    FYBER_GATEWAY_NAME,
    HardwareClass,
    IssuedTicket,
    JobKind,
    JobStatus,
    Lease,
    LeaseAuditEvent,
    LeaseStatus,
    P2Usage,
    PlaneRole,
    ScorecardRecord,
    DuplicatePricingRoundError,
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
    pool_price_key,
    device_secret_matches,
    gateway_secret_matches,
    hash_site_token,
    site_token_matches,
    token_matches,
)
from hypermesh_service.persist import (
    MemoryPersistSession,
    PersistSession,
    devices_from_rows,
    dump_for_persist,
)
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID, configured_primary_gateway_id
from hypermesh_service.read_cache import ReadCache, invalidate_table
from hypermesh_service.seed import seed_marketplace


class _WriteThrough:
    """dict-like view that upserts into the persist session on assignment."""

    def __init__(
        self,
        data: dict,
        *,
        persist: PersistSession,
        table: str,
        tenant_id: uuid.UUID,
        hydrating: Callable[[], bool],
        key_fn: Callable[[Any, Any], Any],
        on_write: Callable[[str, uuid.UUID], None] | None = None,
    ) -> None:
        self._data = data
        self._persist = persist
        self._table = table
        self._tenant_id = tenant_id
        self._hydrating = hydrating
        self._key_fn = key_fn
        self._on_write = on_write

    def _wrote(self) -> None:
        if self._hydrating() or self._on_write is None:
            return
        self._on_write(self._table, self._tenant_id)

    def __setitem__(self, key: Any, value: Any) -> None:
        if not self._hydrating():
            self._persist.upsert(self._table, self._tenant_id, self._key_fn(value, key), dump_for_persist(value))
        self._data[key] = value
        self._wrote()

    def __delitem__(self, key: Any) -> None:
        del self._data[key]
        if not self._hydrating():
            self._persist.delete(self._table, self._tenant_id, key)
            self._wrote()

    def pop(self, key: Any, default: Any = None) -> Any:
        if key not in self._data:
            return default
        value = self._data.pop(key)
        if not self._hydrating():
            self._persist.delete(self._table, self._tenant_id, key)
            self._wrote()
        return value

    def __getitem__(self, key: Any) -> Any:
        return self._data[key]

    def get(self, key: Any, default: Any = None) -> Any:
        return self._data.get(key, default)

    def values(self):
        return self._data.values()

    def items(self):
        return self._data.items()

    def keys(self):
        return self._data.keys()

    def __contains__(self, key: Any) -> bool:
        return key in self._data

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class _RevokedSet:
    def __init__(
        self,
        data: set[uuid.UUID],
        *,
        persist: PersistSession,
        tenant_id: uuid.UUID,
        hydrating: Callable[[], bool],
    ) -> None:
        self._data = data
        self._persist = persist
        self._tenant_id = tenant_id
        self._hydrating = hydrating

    def add(self, lease_id: uuid.UUID) -> None:
        self._data.add(lease_id)
        if not self._hydrating():
            self._persist.upsert(
                "revoked_tickets",
                self._tenant_id,
                lease_id,
                {"lease_id": str(lease_id), "tenant_id": str(self._tenant_id)},
            )

    def discard(self, lease_id: uuid.UUID) -> None:
        self._data.discard(lease_id)
        if not self._hydrating():
            self._persist.delete("revoked_tickets", self._tenant_id, lease_id)

    def __iter__(self):
        return iter(self._data)

    def __contains__(self, lease_id: object) -> bool:
        return lease_id in self._data

    def __len__(self) -> int:
        return len(self._data)


class HypermeshStore:
    def __init__(self, persist: PersistSession | None = None) -> None:
        from hypermesh_service.shared_capacity import SharedCapacity

        from hypermesh_service.updates.freshness import configured_grace

        self.shared_capacity = SharedCapacity.from_environment()
        self.primary_gateway_id = configured_primary_gateway_id()
        self.host_channel_builds = {}
        self.host_update_grace = configured_grace()
        self._persist = persist or MemoryPersistSession()
        self._hydrating = False
        self.classes: dict[uuid.UUID, dict[str, HardwareClass]] = {}
        self.devices: dict[uuid.UUID, dict[uuid.UUID, Device]] = {}
        self.catalog: dict[uuid.UUID, dict[str, CatalogEntry]] = {}
        self.leases: dict[uuid.UUID, dict[uuid.UUID, Lease]] = {}
        self.lease_audit: dict[uuid.UUID, dict[uuid.UUID, LeaseAuditEvent]] = {}
        self.jobs: dict[uuid.UUID, dict[uuid.UUID, CertJob]] = {}
        self.scorecards: dict[uuid.UUID, dict[uuid.UUID, ScorecardRecord]] = {}
        self.tunnels: dict[uuid.UUID, dict[uuid.UUID, Tunnel]] = {}
        self.gateways: dict[uuid.UUID, dict[uuid.UUID, GatewayRecord]] = {}
        self.metrics: dict[uuid.UUID, dict[uuid.UUID, GatewayMetric]] = {}
        self.tickets: dict[uuid.UUID, dict[uuid.UUID, IssuedTicket]] = {}
        self.revoked_tickets: dict[uuid.UUID, set[uuid.UUID]] = {}
        self.renter_key_fingerprints: dict[uuid.UUID, set[str]] = {}
        self.ir_key_fingerprints: dict[uuid.UUID, set[str]] = {}
        self.revoked_renter_key_fingerprints: dict[uuid.UUID, set[str]] = {}
        self.revoked_ir_key_fingerprints: dict[uuid.UUID, set[str]] = {}
        self.site_tokens: dict[uuid.UUID, dict[uuid.UUID, SiteMachineToken]] = {}
        self.sites: dict[uuid.UUID, dict[str, Site]] = {}
        self.auditor_tickets: dict[uuid.UUID, dict[uuid.UUID, AuditorTicket]] = {}
        self.privilege_grants: dict[uuid.UUID, dict[uuid.UUID, PrivilegeGrant]] = {}
        self.device_health: dict[uuid.UUID, dict[uuid.UUID, DeviceHealth]] = {}
        self.fleet_alerts: dict[uuid.UUID, dict[uuid.UUID, FleetAlert]] = {}
        self.fleet_health_config: dict[uuid.UUID, dict[uuid.UUID, FleetHealthConfig]] = {}
        self.pricing_pools: dict[uuid.UUID, dict[str, PricingPool]] = {}
        self.pricing_rounds: dict[uuid.UUID, dict[str, PricingRound]] = {}
        self.pricing_pool_prices: dict[uuid.UUID, dict[str, PricingPoolPrice]] = {}
        self.pricing_orders: dict[uuid.UUID, dict[str, PricingOrder]] = {}
        self.pricing_fills: dict[uuid.UUID, dict[uuid.UUID, PricingFill]] = {}
        self.pricing_cost_inputs: dict[uuid.UUID, dict[uuid.UUID, PricingCostInput]] = {}
        self.pricing_alerts: dict[uuid.UUID, dict[uuid.UUID, PricingAlert]] = {}
        self.read_cache: ReadCache | None = None
        self._persist.hydrate(self)

    def dump(self) -> dict[str, Any]:
        return self._persist.snapshot()

    def _note_read_cache(self, table: str, tenant_id: uuid.UUID) -> None:
        """Drop this replica's listings after a device, catalog, or class upsert.

        A heartbeat writes the device row, so the next ``/nodes`` or host
        chooser read on this process reloads. Other replicas keep the
        previous value until their TTL, which is at most 15 seconds.
        """

        cache = self.read_cache
        if cache is None:
            return
        invalidate_table(cache, table, tenant_id)

    def _view(self, table: str, tenant_id: uuid.UUID, bucket: dict, key_fn) -> _WriteThrough:
        return _WriteThrough(
            bucket,
            persist=self._persist,
            table=table,
            tenant_id=tenant_id,
            hydrating=lambda: self._hydrating,
            key_fn=key_fn,
            on_write=self._note_read_cache,
        )

    @asynccontextmanager
    async def payment_callback_lock(self, tenant_id, billing_record_id, lease_id=None):
        import asyncio

        if lease_id is None:
            context = self._persist.payment_callback_lock(tenant_id, billing_record_id)
        else:
            context = self._persist.payment_callback_lock(tenant_id, billing_record_id, lease_id)
        entered = asyncio.create_task(asyncio.to_thread(context.__enter__))
        try:
            acquired = await asyncio.shield(entered)
            # Stop remote work well before SQL ownership can expire/recover.
            async with asyncio.timeout(120):
                yield acquired
        finally:
            # Cancellation while opening SQL must still release the connection.
            await entered
            await asyncio.to_thread(context.__exit__, None, None, None)

    async def claim_payment_binding(self, tenant_id, billing_record_id):
        import asyncio
        claim = getattr(self._persist, "claim_payment_binding", None)
        if claim is not None:
            # The SQL lock can wait for an in-flight async placement request;
            # never block that request's event loop while waiting.
            await asyncio.to_thread(claim, tenant_id, billing_record_id)

    def classes_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "classes",
            tenant_id,
            self.classes.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def _reload_modeled(
        self,
        table: str,
        tenant_id: uuid.UUID,
        bucket: dict,
        parse,
        key_attr: str,
        *,
        strict: bool = False,
    ) -> None:
        loaded = {}
        options = {"strict": True} if strict else {}
        for payload in self._persist.load_rows(table, tenant_id, **options).values():
            row = parse(payload)
            loaded[getattr(row, key_attr)] = row
        bucket.clear()
        bucket.update(loaded)

    def reload_device_health(self, tenant_id: uuid.UUID) -> None:
        from hypermesh_service.persist import _device_health_from_row

        self._reload_modeled(
            "device_health",
            tenant_id,
            self.device_health.setdefault(tenant_id, {}),
            _device_health_from_row,
            "device_id",
        )

    def reload_fleet_alerts(self, tenant_id: uuid.UUID) -> None:
        from hypermesh_service.persist import _fleet_alert_from_row

        self._reload_modeled(
            "fleet_alerts",
            tenant_id,
            self.fleet_alerts.setdefault(tenant_id, {}),
            _fleet_alert_from_row,
            "id",
        )

    def reload_fleet_health_config(self, tenant_id: uuid.UUID) -> None:
        from hypermesh_service.persist import _fleet_config_from_row

        self._reload_modeled(
            "fleet_health_config",
            tenant_id,
            self.fleet_health_config.setdefault(tenant_id, {}),
            _fleet_config_from_row,
            "tenant_id",
        )

    async def save_agent_device(self, device: Device) -> None:
        from starlette.concurrency import run_in_threadpool

        tenant = device.tenant_id
        await run_in_threadpool(self._persist.upsert_heartbeat, dump_for_persist(device), None)
        self.devices.setdefault(tenant, {})[device.id] = device
        self._note_read_cache("devices", tenant)

    async def save_heartbeat(self, device: Device, health: DeviceHealth) -> None:
        from starlette.concurrency import run_in_threadpool

        tenant = device.tenant_id
        if (health.tenant_id != tenant or health.device_id != device.id
                or health.received_at != device.last_heartbeat_at):
            raise ValueError("Heartbeat and health must describe the same observation")
        await run_in_threadpool(self._persist.upsert_heartbeat, dump_for_persist(device), dump_for_persist(health))
        self.devices.setdefault(tenant, {})[device.id] = device
        self.device_health.setdefault(tenant, {})[device.id] = health
        self._note_read_cache("devices", tenant)

    def devices_with_current_health(self, tenant_id: uuid.UUID) -> dict[uuid.UUID, Device]:
        """Return devices paired with the health rows used by attach_host_health.

        Consume synchronously before yielding. Another worker may have written
        both records since this worker hydrated its fleet health cache.
        """
        from hypermesh_service.persist import _device_health_from_row, _fleet_config_from_row

        rows = self._persist.load_rows_snapshot(("devices", "device_health", "fleet_health_config"), tenant_id)
        devices = devices_from_rows(rows["devices"])
        health = [_device_health_from_row(raw) for raw in rows["device_health"].values()]
        configs = [_fleet_config_from_row(raw) for raw in rows["fleet_health_config"].values()]
        if any(row.tenant_id != tenant_id for row in (*devices.values(), *health, *configs)):
            raise ValueError("Unexpected host health tenant")
        self.device_health[tenant_id] = {row.device_id: row for row in health}
        self.fleet_health_config[tenant_id] = {row.tenant_id: row for row in configs}
        return devices

    def reload_devices(self, tenant_id: uuid.UUID) -> None:
        """Replace this replica's device dict with persist rows for the tenant.

        Write-through updates memory on the writer only. Enroll and other
        device reads must pull enroll_token_hash / used_hash from persist.
        """
        loaded = devices_from_rows(self._persist.load_rows("devices", tenant_id))
        bucket = self.devices.setdefault(tenant_id, {})
        bucket.clear()
        bucket.update(loaded)

    def observe_reboot_health(self, device: Device, health: AgentHealth) -> Device:
        if health.reboot_required is True or health.post_reboot_ready is False:
            held = True
        elif health.reboot_required is False and health.post_reboot_ready is True:
            held = False
        else:
            return device
        self._persist.set_reboot_hold(device.tenant_id, device.id, held)
        return device.model_copy(update={"reboot_required": held})

    def devices_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        self.reload_devices(tenant_id)
        return self._view(
            "devices",
            tenant_id,
            self.devices.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def device_by_enroll_token(
        self, tenant_id: uuid.UUID, raw: str
    ) -> tuple[Device | None, Device | None]:
        """Return (unused_match, already_used_match) after reloading from persist."""
        matched: Device | None = None
        used: Device | None = None
        for device in self.devices_for(tenant_id).values():
            if device.enroll_token_hash and token_matches(raw, device.enroll_token_hash):
                return device, None
            if device.enroll_token_used_hash and token_matches(raw, device.enroll_token_used_hash):
                used = device
        return matched, used

    def reload_host_eligibility(
        self, tenant_id: uuid.UUID, *,
        tables: tuple[str, ...] = ("classes", "catalog", "jobs", "leases"),
    ) -> None:
        """Refresh persisted placement inputs after writes on another replica.

        Read all inputs before replacing any bucket. Database errors must
        propagate rather than turning a failed read into an empty host list.
        Device and disk-health reads already refresh at their own boundaries.
        """
        from hypermesh_service.persist import (
            _catalog_from_row, _class_from_row, _job_from_row, _lease_from_row, _scorecard_from_row,
        )

        inputs = (
            ("classes", self.classes, _class_from_row),
            ("catalog", self.catalog, _catalog_from_row),
            ("jobs", self.jobs, _job_from_row),
            ("leases", self.leases, _lease_from_row),
            ("scorecards", self.scorecards, _scorecard_from_row),
        )
        unknown = set(tables) - {table for table, _, _ in inputs}
        if unknown:
            raise ValueError(f"Unknown host eligibility tables: {sorted(unknown)}")
        loaded = []
        for table, buckets, parse in inputs:
            if table not in tables:
                continue
            rows = {
                row.id: row
                for payload in self._persist.load_rows(table, tenant_id, strict=True).values()
                if (row := parse(payload)).tenant_id == tenant_id
            }
            loaded.append((buckets, rows))
        for buckets, rows in loaded:
            bucket = buckets.setdefault(tenant_id, {})
            bucket.clear()
            bucket.update(rows)

    def catalog_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "catalog",
            tenant_id,
            self.catalog.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def leases_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "leases",
            tenant_id,
            self.leases.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def claim_job_result(self, tenant_id, job_id, updates):
        from hypermesh_service.persist import _job_from_row
        won, payload = self._persist.compare_and_set_job_result(tenant_id, job_id, updates)
        current = _job_from_row(payload) if payload is not None else None
        if current is not None:
            # The SQL claim already persisted this row; do not issue a merge.
            self.jobs.setdefault(tenant_id, {})[job_id] = current
        return won, current

    def add_lease_unless_lab_reserved(self, lease, *, expected_created_at=None, recover_created_at=None) -> bool:
        """Persist a new lease only if its host holds no private lab reservation."""

        from hypermesh_service.persist import dump_for_persist

        if not self._persist.insert_lease_unless_lab_reserved(
            lease.tenant_id, lease.device_id, lease.id, dump_for_persist(lease),
            **({"expected_created_at": expected_created_at} if expected_created_at is not None else {}),
            **({"recover_created_at": recover_created_at} if recover_created_at is not None else {}),
        ):
            return False
        self.leases.setdefault(lease.tenant_id, {})[lease.id] = lease
        self._note_read_cache("leases", lease.tenant_id)
        return True

    def has_lease_completion(self, tenant_id, lease_id):
        """Read original completion evidence from persistence, not this cache."""
        return self._persist.has_lease_completion(tenant_id, lease_id)

    def add_stop_once(self, job):
        """Reuse a durable pending/passed stop, including after financial retry."""
        from hypermesh_service.persist import _job_from_row, dump_for_persist
        existing = self._persist.insert_stop_once(
            job.tenant_id, job.lease_id, job.id, dump_for_persist(job)
        )
        found = _job_from_row(existing) if existing is not None else job
        self.jobs.setdefault(job.tenant_id, {})[found.id] = found
        self._note_read_cache("jobs", job.tenant_id)
        return found

    def add_pending_start_once(self, job):
        """Persist a lease_start unless one is already pending; return the pending one."""

        from hypermesh_service.persist import _job_from_row, dump_for_persist

        existing = self._persist.insert_pending_start_once(
            job.tenant_id, job.lease_id, job.id, dump_for_persist(job)
        )
        if existing is not None:
            found = _job_from_row(existing)
            self.jobs.setdefault(job.tenant_id, {})[found.id] = found
            self._note_read_cache("jobs", job.tenant_id)
            return found
        self.jobs.setdefault(job.tenant_id, {})[job.id] = job
        self._note_read_cache("jobs", job.tenant_id)
        return job

    def reserve_lab_jobs(self, device: Device, jobs: tuple[CertJob, ...]) -> bool:
        payloads = tuple(dump_for_persist(job) for job in jobs)
        if not self._persist.reserve_lab_jobs(device.tenant_id, device.id, payloads):
            return False
        self.jobs.setdefault(device.tenant_id, {}).update((job.id, job) for job in jobs)
        self._note_read_cache("jobs", device.tenant_id)
        return True

    def reserved_lab_devices(self, tenant_id: uuid.UUID) -> set[uuid.UUID]:
        return self._persist.reserved_lab_devices(tenant_id)

    def claim_lease_transition(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        *,
        expect_status: LeaseStatus,
        status: LeaseStatus | None = None,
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
        """Move a lease only while ``status`` matches and ``failed_at`` is null.

        ``close_requested_at`` is written in the same update as ``status``.
        ``ended_at`` finishes a claimed close, writing the charged
        ``gross_cents`` in the same update. It is set only while ``ended_at``
        is still null, so one caller wins.

        The persist session runs ``UPDATE ... WHERE status = :expect AND
        failed_at IS NULL RETURNING``. A lost claim reloads that row.
        """

        won = self._persist.compare_and_set_lease(
            tenant_id,
            lease_id,
            expect_status=str(expect_status),
            status=None if status is None else str(status),
            failed_at=failed_at,
            close_requested_at=close_requested_at,
            ended_at=ended_at,
            gross_cents=gross_cents,
            accounting_reconciliation=accounting_reconciliation,
            private_open=private_open,
            lab_free=lab_free,
            contract_live=contract_live,
            reconcile_ended=reconcile_ended,
        )
        from hypermesh_service.persist import _lease_from_row

        payload = self._persist.load_rows("leases", tenant_id).get(str(lease_id))
        if payload is not None:
            self.leases.setdefault(tenant_id, {})[lease_id] = _lease_from_row(payload)
        return won

    def lease_audit_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "lease_audit",
            tenant_id,
            self.lease_audit.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def jobs_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "jobs",
            tenant_id,
            self.jobs.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def scorecards_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "scorecards",
            tenant_id,
            self.scorecards.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def known_tenant_ids(self) -> list[uuid.UUID]:
        """Tenants from persist, not from keys a request may have added here."""

        return self._persist.known_tenant_ids()

    def try_tenant_job_lock(self, tenant_id: uuid.UUID, job: str) -> bool:
        """Cross-replica lock for one timer pass on one tenant.

        Same keyed advisory lock as pricing rounds, with its own key.
        """

        return self._persist.try_pricing_round_lock(tenant_id, f"job:{job}")

    def release_tenant_job_lock(self, tenant_id: uuid.UUID, job: str) -> None:
        self._persist.release_pricing_round_lock(tenant_id, f"job:{job}")

    def lease_by_id(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> Lease | None:
        """One owner row; no history scan or fallback to this replica's cache."""
        from hypermesh_service.persist import _lease_from_row

        payload = self._persist.load_lease_row(tenant_id, lease_id)
        if payload is None:
            return None
        lease = _lease_from_row(payload)
        return lease if lease.id == lease_id and lease.tenant_id == tenant_id else None

    def leases_with_status(
        self, tenant_id: uuid.UUID, statuses: frozenset[LeaseStatus]
    ) -> list[Lease]:
        """Persisted leases in ``statuses``, refreshed into this replica's view.

        Reads only those rows, so a timer can poll live leases without
        loading the tenant's lease history.
        """
        from hypermesh_service.persist import _lease_from_row

        rows = self._persist.load_lease_rows_with_status(
            tenant_id, frozenset(str(status) for status in statuses)
        )
        bucket = self.leases.setdefault(tenant_id, {})
        found: list[Lease] = []
        for payload in rows.values():
            lease = _lease_from_row(payload)
            bucket[lease.id] = lease
            found.append(lease)
        return found

    def reload_billing_state(self, tenant_id: uuid.UUID) -> None:
        """Owner HTTP commands update SQL; refresh this replica's lease views."""
        from hypermesh_service.persist import _lease_from_row, _lease_audit_from_row
        self._reload_modeled('lease_audit',tenant_id,self.lease_audit.setdefault(tenant_id,{}),_lease_audit_from_row,'id')
        self._note_read_cache('lease_audit',tenant_id)
        self._reload_modeled('leases',tenant_id,self.leases.setdefault(tenant_id,{}),_lease_from_row,'id')
        self._note_read_cache('leases',tenant_id)



    def tunnel_allocation_lock(self, tenant_id: uuid.UUID):
        return self._persist.tunnel_allocation_lock(tenant_id)

    def reload_tunnels(self, tenant_id: uuid.UUID) -> None:
        from hypermesh_service.persist import _tunnel_from_row

        loaded = {
            row.id: row
            for payload in self._persist.load_rows("tunnels", tenant_id, strict=True).values()
            for row in [_tunnel_from_row(payload)]
        }
        self.tunnels[tenant_id] = loaded

    def tunnels_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        if not self._hydrating:
            self.reload_tunnels(tenant_id)
        return _WriteThrough(
            self.tunnels.setdefault(tenant_id, {}),
            persist=self._persist,
            table="tunnels",
            tenant_id=tenant_id,
            hydrating=lambda: self._hydrating,
            key_fn=lambda obj, key: obj.id,
        )

    def reload_gateways(self, tenant_id: uuid.UUID) -> None:
        from hypermesh_service.persist import _gateway_from_row
        self.gateways[tenant_id] = {
            row.id: row for payload in self._persist.load_rows("gateways", tenant_id, strict=True).values()
            for row in [_gateway_from_row(payload)]
        }

    def gateways_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "gateways",
            tenant_id,
            self.gateways.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def metrics_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "metrics",
            tenant_id,
            self.metrics.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def renter_for_gateway_lease(self, tenant_id: uuid.UUID, gateway_id: uuid.UUID, lease_id: uuid.UUID) -> uuid.UUID | None:
        return self._persist.renter_for_gateway_lease(tenant_id, gateway_id, lease_id)

    def reload_gateway_tickets(self, tenant_id: uuid.UUID) -> None:
        """Read revocations before serving grants on an already hydrated replica."""
        from hypermesh_service.persist import _ticket_from_row, _lease_from_row

        # One snapshot: a ticket cannot be read without the revocation that
        # committed before it.
        snapshot = self._persist.load_rows_snapshot(("revoked_tickets", "tickets", "leases"), tenant_id)
        revoked = {uuid.UUID(str(payload.get("lease_id") or key))
            for key, payload in snapshot["revoked_tickets"].items()}
        tickets = {ticket.lease_id: ticket
            for payload in snapshot["tickets"].values()
            if payload.get("status", "active") == "active"
            and (ticket := _ticket_from_row(payload)).lease_id not in revoked}
        self.revoked_tickets[tenant_id] = revoked
        self.tickets[tenant_id] = tickets
        self.leases[tenant_id] = {uuid.UUID(str(key)): _lease_from_row(payload) for key,payload in snapshot["leases"].items()}

    def tickets_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "tickets",
            tenant_id,
            self.tickets.setdefault(tenant_id, {}),
            lambda obj, key: obj.lease_id,
        )

    def site_tokens_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "site_tokens",
            tenant_id,
            self.site_tokens.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def sites_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "sites",
            tenant_id,
            self.sites.setdefault(tenant_id, {}),
            lambda obj, key: obj.site_id,
        )

    def reload_sites(self, tenant_id: uuid.UUID) -> None:
        """Site owners are read from persist so another replica's write is seen."""

        from hypermesh_service.persist import _site_from_row

        self._reload_modeled(
            "sites",
            tenant_id,
            self.sites.setdefault(tenant_id, {}),
            _site_from_row,
            "site_id",
            # Ownership decisions must fail closed: a read error raises
            # instead of looking like a site without an owner.
            strict=True,
        )

    def reload_site_tokens(self, tenant_id: uuid.UUID) -> None:
        """Read site tokens from persist so tokens minted on another replica are seen."""

        from hypermesh_service.persist import _site_token_from_row

        self._reload_modeled(
            "site_tokens",
            tenant_id,
            self.site_tokens.setdefault(tenant_id, {}),
            _site_token_from_row,
            "id",
            strict=True,
        )

    def refresh_site_token(
        self, tenant_id: uuid.UUID, token_id: uuid.UUID
    ) -> SiteMachineToken | None:
        """The persisted token row, so a revocation on another replica is seen.

        Only the presented row is read, by its unique secret hash, so the
        cost does not grow with the number of tokens in the tenant. A row
        that is gone from persist is dropped from this replica's cache. A
        persist error propagates (fail closed).
        """

        bucket = self.site_tokens.setdefault(tenant_id, {})
        cached = bucket.get(token_id)
        load = getattr(self._persist, "load_site_token_by_hash", None)
        if load is None or cached is None or not cached.secret_hash:
            self.reload_site_tokens(tenant_id)
            return bucket.get(token_id)
        payload = load(cached.secret_hash)
        if not payload:
            bucket.pop(token_id, None)
            return None
        from hypermesh_service.persist import _site_token_from_row

        row = _site_token_from_row(payload)
        if row.id != token_id or row.tenant_id != tenant_id:
            bucket.pop(token_id, None)
            return None
        bucket[token_id] = row
        return row

    def assign_site_owner(
        self, tenant_id: uuid.UUID, site_id: str, owner_org: uuid.UUID
    ) -> int:
        """Set an existing site's owner and revoke its live tokens atomically.

        Returns the number of tokens revoked.
        """

        revoked = self._persist.assign_site_owner(
            tenant_id, site_id, owner_org, datetime.now(UTC)
        )
        self._note_read_cache("sites", tenant_id)
        self._note_read_cache("site_tokens", tenant_id)
        self.reload_sites(tenant_id)
        self.reload_site_tokens(tenant_id)
        return revoked

    def insert_site_token_if_owner(
        self, token: SiteMachineToken, owner_org: uuid.UUID | None
    ) -> bool:
        """Persist a token only while its site's owner is still owner_org (None: no owner)."""

        inserted = self._persist.insert_site_token_if_owner(
            token.tenant_id, token.site_id, owner_org, dump_for_persist(token)
        )
        self._note_read_cache("site_tokens", token.tenant_id)
        if inserted:
            # Cache only the new row; reloading the tenant's tokens would cost
            # one read per token ever minted there.
            self.site_tokens.setdefault(token.tenant_id, {})[token.id] = token
        return inserted

    def bind_device_site_if_owner(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID, site_id: str, owner_org: uuid.UUID
    ) -> bool:
        """Bind a device to a site only while owner_org owns it; refresh the cache."""

        bound = self._persist.bind_device_site_if_owner(tenant_id, device_id, site_id, owner_org)
        self._note_read_cache("devices", tenant_id)
        self.reload_devices(tenant_id)
        return bound

    def record_meter_reading(self, tenant_id, lease_id, *, meter, quantity, batch_id):
        return self._persist.record_meter_reading(
            tenant_id, lease_id, meter=meter, quantity=quantity, batch_id=batch_id)

    def add_lease_usage(
        self, tenant_id: uuid.UUID, lease_id: uuid.UUID, *, tokens: int, loaded_hours: int
    ) -> P2Usage | None:
        """Increment P2 usage with one conditional update.

        Only ``token_count`` and ``loaded_hours`` change, and only while the
        lease is active with no recorded failure. A replica with a stale copy
        cannot revive or overwrite a lease another replica has moved on.
        Returns the stored counters (from ``RETURNING``), or None if refused.
        Database errors propagate.
        """

        counters = self._persist.add_lease_usage(
            tenant_id, lease_id, tokens=tokens, loaded_hours=loaded_hours
        )
        if counters is None:
            return None
        usage = P2Usage(token_count=counters[0], loaded_hours=counters[1])
        cached = self.leases.get(tenant_id, {}).get(lease_id)
        if cached is not None:
            # Refresh this replica's view of the usage only; the row is not
            # written back.
            self.leases[tenant_id][lease_id] = cached.model_copy(update={"usage": usage})
        return usage

    def insert_job_if_site_token_live(self, job: CertJob, token_id: uuid.UUID) -> bool:
        """Persist a new job only while a site token is live; cache it if stored."""

        inserted = self._persist.insert_job_if_site_token_live(
            job.tenant_id, token_id, dump_for_persist(job), datetime.now(UTC)
        )
        if inserted:
            self.jobs.setdefault(job.tenant_id, {})[job.id] = job
            self._note_read_cache("jobs", job.tenant_id)
        return inserted

    def create_site_once(self, site: Site) -> Site:
        """Insert unless the site_id already exists; return the stored row."""

        self._persist.insert_site_once(site.tenant_id, dump_for_persist(site))
        self._note_read_cache("sites", site.tenant_id)
        self.reload_sites(site.tenant_id)
        return self.sites[site.tenant_id].get(site.site_id, site)

    def auditor_tickets_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "auditor_tickets",
            tenant_id,
            self.auditor_tickets.setdefault(tenant_id, {}),
            lambda obj, key: obj.ticket_id,
        )

    def auditor_ticket_by_upsert_key(self, tenant_id: uuid.UUID, key: tuple) -> AuditorTicket | None:
        for ticket in self.auditor_tickets_for(tenant_id).values():
            if ticket_upsert_key(ticket) == key:
                return ticket
        return None

    def privilege_grants_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "privilege_grants",
            tenant_id,
            self.privilege_grants.setdefault(tenant_id, {}),
            lambda obj, key: obj.grant_id,
        )

    def privilege_grant_by_natural_key(
        self, tenant_id: uuid.UUID, site_id: str, incident_id: uuid.UUID, trace_id: uuid.UUID
    ) -> PrivilegeGrant | None:
        want = propose_natural_key(site_id, incident_id, trace_id)
        for grant in self.privilege_grants_for(tenant_id).values():
            if grant_natural_key(grant) == want:
                return grant
        return None

    def privilege_grant_by_idempotency_key(
        self, tenant_id: uuid.UUID, site_id: str, idempotency_key: str
    ) -> PrivilegeGrant | None:
        for grant in self.privilege_grants_for(tenant_id).values():
            if grant.site_id == site_id and grant.idempotency_key == idempotency_key:
                return grant
        return None

    def device_health_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "device_health",
            tenant_id,
            self.device_health.setdefault(tenant_id, {}),
            lambda obj, key: obj.device_id,
        )

    def fleet_alerts_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "fleet_alerts",
            tenant_id,
            self.fleet_alerts.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def fleet_health_config_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "fleet_health_config",
            tenant_id,
            self.fleet_health_config.setdefault(tenant_id, {}),
            lambda obj, key: obj.tenant_id,
        )

    def pricing_pools_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_pools",
            tenant_id,
            self.pricing_pools.setdefault(tenant_id, {}),
            lambda obj, key: obj.pool_id,
        )

    def pricing_rounds_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_rounds",
            tenant_id,
            self.pricing_rounds.setdefault(tenant_id, {}),
            lambda obj, key: obj.round_id,
        )

    def pricing_pool_prices_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_pool_prices",
            tenant_id,
            self.pricing_pool_prices.setdefault(tenant_id, {}),
            lambda obj, key: pool_price_key(obj.round_id, obj.pool_id),
        )

    def pricing_orders_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_orders",
            tenant_id,
            self.pricing_orders.setdefault(tenant_id, {}),
            lambda obj, key: obj.order_id,
        )

    def pricing_fills_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_fills",
            tenant_id,
            self.pricing_fills.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def pricing_cost_inputs_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_cost_inputs",
            tenant_id,
            self.pricing_cost_inputs.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def pricing_alerts_for(self, tenant_id: uuid.UUID) -> _WriteThrough:
        return self._view(
            "pricing_alerts",
            tenant_id,
            self.pricing_alerts.setdefault(tenant_id, {}),
            lambda obj, key: obj.id,
        )

    def save_pricing_pool(self, row: PricingPool) -> None:
        self.pricing_pools_for(row.tenant_id)[row.pool_id] = row

    def insert_pricing_round(self, row: PricingRound) -> None:
        """Insert a round. A conflicting round_id or idempotency key is not overwritten."""

        for bucket in self.pricing_rounds.values():
            if row.round_id in bucket:
                raise DuplicatePricingRoundError(row.round_id)
        for existing in self.pricing_rounds.get(row.tenant_id, {}).values():
            if existing.idempotency_key == row.idempotency_key:
                raise DuplicatePricingRoundError(existing.round_id)
        if not self._persist.insert_pricing_round_once(
            row.tenant_id, row.round_id, dump_for_persist(row)
        ):
            raise DuplicatePricingRoundError(row.round_id)
        # The session already has the row. Assigning through the write-through
        # view would merge and could replace another replica's commit.
        self.pricing_rounds.setdefault(row.tenant_id, {})[row.round_id] = row

    def try_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> bool:
        return self._persist.try_pricing_round_lock(tenant_id, round_id)

    def release_pricing_round_lock(self, tenant_id: uuid.UUID, round_id: str) -> None:
        self._persist.release_pricing_round_lock(tenant_id, round_id)

    def persisted_pricing_round(self, tenant_id: uuid.UUID, round_id: str) -> PricingRound | None:
        """Round row in the shared session, including one written by another store."""

        payload = self._persist.load_rows("pricing_rounds", tenant_id).get(round_id)
        if not payload:
            return None
        return PricingRound.model_validate(payload)

    def persisted_pricing_round_for_hash(
        self, tenant_id: uuid.UUID, request_hash: str
    ) -> PricingRound | None:
        token = request_hash.strip().lower()
        for payload in self._persist.load_rows("pricing_rounds", tenant_id).values():
            if str(payload.get("request_hash") or "").lower() == token:
                return PricingRound.model_validate(payload)
            if str(payload.get("idempotency_key") or "").lower() == token:
                return PricingRound.model_validate(payload)
        return None

    def pricing_round(self, round_id: str) -> PricingRound | None:
        """round_id is the primary key, so it is unique across tenants."""

        for bucket in self.pricing_rounds.values():
            found = bucket.get(round_id)
            if found is not None:
                return found
        return None

    def pricing_round_for_hash(
        self, tenant_id: uuid.UUID, request_hash: str
    ) -> PricingRound | None:
        """Match a stored round on request_hash or the idempotency key."""

        token = request_hash.strip().lower()
        for row in self.pricing_rounds.get(tenant_id, {}).values():
            if row.request_hash == token or row.idempotency_key == token:
                return row
        return None

    def reveal_pricing_lottery_seed(
        self, tenant_id: uuid.UUID, round_id: str, lottery_seed: str
    ) -> PricingRound:
        current = self.pricing_rounds_for(tenant_id)[round_id]
        revealed = PricingRound.model_validate(
            current.model_dump() | {"lottery_seed": lottery_seed}
        )
        self.pricing_rounds_for(tenant_id)[round_id] = revealed
        return revealed

    def save_pool_price(self, row: PricingPoolPrice) -> None:
        self.pricing_pool_prices_for(row.tenant_id)[pool_price_key(row.round_id, row.pool_id)] = row

    def pool_price(
        self, tenant_id: uuid.UUID, round_id: str, pool_id: str
    ) -> PricingPoolPrice | None:
        return self.pricing_pool_prices_for(tenant_id).get(pool_price_key(round_id, pool_id))

    def save_pricing_order(self, row: PricingOrder) -> None:
        self.pricing_orders_for(row.tenant_id)[row.order_id] = row

    def save_pricing_fill(self, row: PricingFill) -> None:
        self.pricing_fills_for(row.tenant_id)[row.id] = row

    def fills_for_round(self, tenant_id: uuid.UUID, round_id: str) -> list[PricingFill]:
        rows = [
            row
            for row in self.pricing_fills_for(tenant_id).values()
            if row.round_id == round_id
        ]
        rows.sort(key=lambda row: (row.order_id, row.rung_index))
        return rows

    def save_pricing_cost_input(self, row: PricingCostInput) -> None:
        self.pricing_cost_inputs_for(row.tenant_id)[row.id] = row

    def save_pricing_alert(self, row: PricingAlert) -> None:
        self.pricing_alerts_for(row.tenant_id)[row.id] = row

    def revoked_tickets_for(self, tenant_id: uuid.UUID) -> _RevokedSet:
        return _RevokedSet(
            self.revoked_tickets.setdefault(tenant_id, set()),
            persist=self._persist,
            tenant_id=tenant_id,
            hydrating=lambda: self._hydrating,
        )

    def renter_key_fingerprints_for(self, tenant_id: uuid.UUID) -> set[str]:
        return self.renter_key_fingerprints.setdefault(tenant_id, set())

    def ir_key_fingerprints_for(self, tenant_id: uuid.UUID) -> set[str]:
        return self.ir_key_fingerprints.setdefault(tenant_id, set())

    def publish_renter_key_fingerprint(self, tenant_id: uuid.UUID, fingerprint: str) -> str:
        fp = fingerprint.strip().lower()
        self.renter_key_fingerprints_for(tenant_id).add(fp)
        self.revoked_renter_key_fingerprints.setdefault(tenant_id, set()).discard(fp)
        return fp

    def publish_ir_key_fingerprint(self, tenant_id: uuid.UUID, fingerprint: str) -> str:
        fp = fingerprint.strip().lower()
        self.ir_key_fingerprints_for(tenant_id).add(fp)
        self.revoked_ir_key_fingerprints.setdefault(tenant_id, set()).discard(fp)
        return fp

    def revoke_renter_key_fingerprint(self, tenant_id: uuid.UUID, fingerprint: str) -> str:
        fp = fingerprint.strip().lower()
        self.renter_key_fingerprints_for(tenant_id).discard(fp)
        self.revoked_renter_key_fingerprints.setdefault(tenant_id, set()).add(fp)
        return fp

    def revoke_ir_key_fingerprint(self, tenant_id: uuid.UUID, fingerprint: str) -> str:
        fp = fingerprint.strip().lower()
        self.ir_key_fingerprints_for(tenant_id).discard(fp)
        self.revoked_ir_key_fingerprints.setdefault(tenant_id, set()).add(fp)
        return fp

    def revoked_key_fingerprints_for(self, tenant_id: uuid.UUID) -> set[str]:
        revoked = set(self.revoked_renter_key_fingerprints.get(tenant_id, set()))
        revoked.update(self.revoked_ir_key_fingerprints.get(tenant_id, set()))
        return revoked

    def renter_key_index(self) -> list[tuple[uuid.UUID, str, str]]:
        """(tenant_id, fingerprint, kind) for every published key. Not lease-scoped."""

        rows: list[tuple[uuid.UUID, str, str]] = []
        for tenant_id, fingerprints in self.renter_key_fingerprints.items():
            for fingerprint in sorted(fingerprints):
                rows.append((tenant_id, fingerprint, "renter"))
        for tenant_id, fingerprints in self.ir_key_fingerprints.items():
            for fingerprint in sorted(fingerprints):
                rows.append((tenant_id, fingerprint, "ir"))
        return rows

    def tunnel_for_lease(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> Tunnel | None:
        matches = [t for t in self.tunnels_for(tenant_id).values() if t.lease_id == lease_id]
        if not matches:
            return None
        matches.sort(key=lambda tunnel: tunnel.created_at, reverse=True)
        return matches[0]

    def tunnel_for_device(self, tenant_id: uuid.UUID, device_id: uuid.UUID) -> Tunnel | None:
        matches = [t for t in self.tunnels_for(tenant_id).values() if t.device_id == device_id]
        if not matches:
            return None
        matches.sort(key=lambda tunnel: tunnel.created_at, reverse=True)
        return matches[0]

    def device_by_secret(self, tenant_id: uuid.UUID, secret: str) -> Device | None:
        for device in self.devices_for(tenant_id).values():
            if device.device_secret_hash and device_secret_matches(secret, device.device_secret_hash):
                return device
        return None

    def gateway_by_secret(self, tenant_id: uuid.UUID, secret: str) -> GatewayRecord | None:
        # A separate Plane owner job can register the Gateway after startup.
        self.reload_gateways(tenant_id)
        for gateway in self.gateways_for(tenant_id).values():
            if gateway.secret_hash and gateway_secret_matches(secret, gateway.secret_hash):
                return gateway
        return None

    def site_token_by_secret(self, secret: str) -> SiteMachineToken | None:
        """The token for this secret.

        This replica's list is checked first. A miss loads the row from
        persist by its hash, so a mint stored on another replica is visible
        here. The caller still rejects a revoked or expired row.
        """

        for by_tenant in self.site_tokens.values():
            for row in by_tenant.values():
                if row.secret_hash and site_token_matches(secret, row.secret_hash):
                    return row
        load = getattr(self._persist, "load_site_token_by_hash", None)
        if load is None:
            return None
        payload = load(hash_site_token(secret))
        if not payload or not payload.get("secret_hash"):
            return None
        if not site_token_matches(secret, str(payload["secret_hash"])):
            return None
        from hypermesh_service.persist import _site_token_from_row

        loaded = _site_token_from_row(payload)
        self.site_tokens.setdefault(loaded.tenant_id, {})[loaded.id] = loaded
        return loaded

    def default_gateway(self, tenant_id: uuid.UUID) -> GatewayRecord | None:
        return self.primary_gateway(tenant_id)

    def primary_gateway(self, tenant_id: uuid.UUID) -> GatewayRecord | None:
        registry = self.gateways_for(tenant_id)
        if tenant_id == MARKETPLACE_TENANT_ID and self.primary_gateway_id is not None:
            record = registry.get(self.primary_gateway_id)
            if record is None or record.tenant_id != tenant_id or record.role != PlaneRole.GATEWAY:
                return None
            return record
        gateways = list(registry.values())
        for record in gateways:
            if record.name == FYBER_GATEWAY_NAME:
                return record
        if not gateways:
            return None
        gateways.sort(key=lambda row: row.created_at)
        return gateways[0]

    def lease_start_job(self, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> CertJob | None:
        lease = self.leases.get(tenant_id, {}).get(lease_id)
        jobs = [job for job in self.jobs_for(tenant_id).values()
                if job.kind is JobKind.LEASE_START and job.lease_id == lease_id]
        if lease is not None and lease.private_model is not None:
            from hypermesh_service.leases import _start_matches_private_pin
            jobs = [job for job in jobs if _start_matches_private_pin(job, lease)]
            jobs.sort(key=lambda job: (job.created_at, job.id.int), reverse=True)
        return jobs[0] if jobs else None

    def serial_taken(
        self, tenant_id: uuid.UUID, serial: str, *, exclude: uuid.UUID | None = None
    ) -> bool:
        for device in self.devices_for(tenant_id).values():
            if device.serial == serial and device.id != exclude and device.archived_at is None:
                return True
        return False

    def lease_by_billing_record(self, billing_record_id: uuid.UUID) -> Lease | None:
        for by_tenant in self.leases.values():
            for lease in by_tenant.values():
                if lease.billing_record_id == billing_record_id:
                    return lease
        return None

    def next_pending_job(self, tenant_id: uuid.UUID, device_id: uuid.UUID) -> CertJob | None:
        """Next job for this device, including the lab_pull disk gate.

        Lease and sell jobs stay ahead of cert jobs. A lab_pull the last
        heartbeat cannot hold is not returned. Missing free space is not
        room. A missing device keeps the ungated ordering so a job row is
        not dropped on a lookup miss.
        """

        device = self.devices_for(tenant_id).get(device_id)
        if device is not None:
            from hypermesh_service.lab_pull_disk import next_agent_job

            return next_agent_job(self, device)
        pending = [
            job
            for job in self.jobs_for(tenant_id).values()
            if job.device_id == device_id and job.status is JobStatus.PENDING
        ]
        pending.sort(key=lambda job: job.created_at)
        # Init certification (path_b / compact_cert) waits behind lease and sell jobs.
        other = [job for job in pending if job.kind not in CERT_JOB_KINDS]
        if other:
            return other[0]
        return pending[0] if pending else None

    def path_b_jobs_for_device(
        self, tenant_id: uuid.UUID, device_id: uuid.UUID
    ) -> list[CertJob]:
        jobs = [
            job
            for job in self.jobs_for(tenant_id).values()
            if job.device_id == device_id and job.kind is JobKind.PATH_B
        ]
        jobs.sort(key=lambda job: job.created_at, reverse=True)
        return jobs

    def path_b_job_by_id(self, tenant_id: uuid.UUID, run_id: uuid.UUID) -> CertJob | None:
        job = self.jobs_for(tenant_id).get(run_id)
        if job is None or job.kind is not JobKind.PATH_B:
            return None
        return job

    def active_lease_on_device(self, tenant_id: uuid.UUID, device_id: uuid.UUID) -> Lease | None:
        live = {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE}
        for lease in self.leases_for(tenant_id).values():
            if lease.device_id == device_id and lease.status in live:
                return lease
        return None


def new_seeded_store(persist: PersistSession | None = None) -> HypermeshStore:
    store = HypermeshStore(persist)
    if os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "production":
        from hypermesh_service.tunnels import production_wireguard_route

        production_wireguard_route(MARKETPLACE_TENANT_ID)
    seed_marketplace(store)
    return store
