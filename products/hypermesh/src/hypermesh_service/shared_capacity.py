"""Durable reservation of physical capacity shared by independent Planes."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, create_engine, event, func, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.database_budget import CAPACITY_CONNECTIONS, pool_options
from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX


def configured_devices(device_json):
    rows = json.loads(device_json or '')
    if not isinstance(rows, list) or not rows or any(
        not isinstance(row, dict) or row.keys() != {'tenant_id', 'device_id'} for row in rows
    ):
        raise ValueError
    devices = {(UUID(row['tenant_id']), UUID(row['device_id'])) for row in rows}
    if len(rows) != len(devices) or any(not tenant.int or not device.int for tenant, device in devices):
        raise ValueError
    return devices


def invalid(setting):
    return RuntimeError(f'Invalid shared host capacity authority configuration: HYPERMESH_SHARED_CAPACITY_{setting}')


def participant_source(source, device_json):
    if source == 'database':
        if device_json is not None:
            raise invalid('DEVICES conflicts with HYPERMESH_SHARED_CAPACITY_SOURCE')
        return None
    if source is not None:
        raise invalid('SOURCE')
    try:
        return configured_devices(device_json)
    except (ValueError, TypeError, AttributeError):
        raise invalid('DEVICES') from None


def capacity_url(dsn, database, password, identity):
    try:
        url = make_url(dsn or '')
    except (ValueError, SQLAlchemyError):
        raise invalid('DSN') from None
    if url.drivername != 'postgresql+psycopg' or url.query.get('sslmode') != 'verify-full' or not url.host:
        raise invalid('DSN')
    if database:
        if identity is not None:
            raise invalid('MANAGED_IDENTITY_CLIENT_ID conflicts with HYPERMESH_SHARED_CAPACITY_SOURCE')
        if url.database != 'host_capacity' or not url.username or url.password is not None:
            raise invalid('DSN')
        if password is None:  # libpq password file
            return url
        if not password.strip():
            raise invalid('PASSWORD')
        return url.set(password=password)
    if password is not None:
        raise invalid('PASSWORD requires HYPERMESH_SHARED_CAPACITY_SOURCE')
    if identity is not None:
        if not url.username or url.password is not None:
            raise invalid('DSN conflicts with HYPERMESH_SHARED_CAPACITY_MANAGED_IDENTITY_CLIENT_ID')
        try:
            if not UUID(identity).int:
                raise ValueError
        except ValueError:
            raise invalid('MANAGED_IDENTITY_CLIENT_ID') from None
    return url


class SharedCapacity:
    def __init__(self, devices, engine, *, database_source=False):
        self.database_source = database_source
        self._devices = devices
        self.engine = engine

    @classmethod
    def from_environment(cls):
        device_json = os.environ.get('HYPERMESH_SHARED_CAPACITY_DEVICES')
        dsn = os.environ.get('HYPERMESH_SHARED_CAPACITY_DSN')
        identity = os.environ.get('HYPERMESH_SHARED_CAPACITY_MANAGED_IDENTITY_CLIENT_ID')
        source = os.environ.get('HYPERMESH_SHARED_CAPACITY_SOURCE')
        password = os.environ.get('HYPERMESH_SHARED_CAPACITY_PASSWORD')
        if all(value is None for value in (device_json, dsn, identity, source, password)):
            return None
        devices = participant_source(source, device_json)
        url = capacity_url(dsn, source == 'database', password, identity)
        engine = create_engine(url, pool_pre_ping=True, hide_parameters=True,
                               connect_args={'connect_timeout': 3, 'options': '-c statement_timeout=4000'},
                               **pool_options(CAPACITY_CONNECTIONS))
        if identity is not None:
            from azure.core.exceptions import AzureError
            from azure.identity import ManagedIdentityCredential

            credential = ManagedIdentityCredential(client_id=identity)

            @event.listens_for(engine, 'do_connect')
            def connect_with_managed_identity(dialect, record, args, parameters):
                try:
                    parameters['password'] = credential.get_token(
                        'https://ossrdbms-aad.database.windows.net/.default'
                    ).token
                except AzureError:
                    raise HTTPException(503, 'Shared host capacity identity unavailable') from None

        return cls(devices, engine, database_source=source == 'database')

    @property
    def participants_loaded(self):
        return self._devices is not None

    @property
    def devices(self):
        if not self.participants_loaded:
            raise HTTPException(503, 'Shared capacity participants not loaded')
        return self._devices

    def refresh_devices(self):
        if self.database_source:
            rows = self._read('SELECT tenant_id, device_id FROM host_capacity.my_devices()')
            self._devices = {(tenant, device) for tenant, device in rows}

    def covers(self, lease):
        return (lease.tenant_id, lease.device_id) in self.devices

    def _read(self, statement, **parameters):
        try:
            with self.engine.begin() as connection:
                return connection.execute(text(statement), parameters).all()
        except SQLAlchemyError as exc:
            logging.getLogger(__name__).warning(
                'Capacity read failed: %s SQLSTATE=%s', type(exc).__name__,
                getattr(getattr(exc, 'orig', None), 'sqlstate', None),
            )
            raise HTTPException(503, 'Shared host capacity authority unavailable') from None

    def maintenance(self, tenant, device, operation, action):
        rows = self._read("SELECT host_capacity.maintenance(:tenant,:device,:operation,:action)",
                          tenant=tenant, device=device, operation=operation, action=action)
        return rows[0][0]

    async def maintenance_clear(self, tenant, device):
        rows = await asyncio.to_thread(
            self._read, 'SELECT host_capacity.maintenance_clear(:tenant, :device)',
            tenant=tenant, device=device,
        )
        return len(rows) == 1 and rows[0][0] is True

    async def reserve(self, lease):
        rows = await asyncio.to_thread(self._read, 'SELECT host_capacity.reserve(:tenant, :device, :lease)',
                                       tenant=lease.tenant_id, device=lease.device_id, lease=lease.id)
        if rows[0][0] is not True:
            raise HTTPException(409, 'Shared host capacity already reserved')

    async def require_reservation(self, lease):
        rows = await asyncio.to_thread(self._read, 'SELECT host_capacity.owns(:tenant, :device, :lease)',
                                       tenant=lease.tenant_id, device=lease.device_id, lease=lease.id)
        if rows[0][0] is not True:
            raise HTTPException(409, 'Lease has no shared host capacity reservation')

    async def reconcile(self, store, tenant):
        if not any(bound_tenant == tenant for bound_tenant, _ in self.devices):
            return
        pending = await asyncio.to_thread(self._read, 'SELECT * FROM host_capacity.pending(:tenant)', tenant=tenant)
        for device, lease in pending:
            if (tenant, device) not in self.devices:
                continue
            async with store.payment_callback_lock(tenant, lease) as acquired:
                if acquired and await asyncio.to_thread(_capacity_released, store, tenant, device, lease):
                    await asyncio.to_thread(self._read, 'SELECT host_capacity.release(:tenant, :device, :lease)',
                                            tenant=tenant, device=device, lease=lease)


    async def certification_reservation(self, tenant, device, run, *, reserve):
        statement = ('SELECT host_capacity.reserve_certification(:tenant, :device, :run)' if reserve
                     else 'SELECT host_capacity.owns_certification(:tenant, :device, :run)')
        rows = await asyncio.to_thread(self._read, statement, tenant=tenant, device=device, run=run)
        if rows[0][0] is not True:
            raise HTTPException(409, 'Shared certification capacity unavailable for this run')

    async def reconcile_certifications(self, store, tenant):
        if not any(bound_tenant == tenant for bound_tenant, _ in self.devices):
            return
        # Existing capacity databases may still expose only the lease API.
        supported = await asyncio.to_thread(
            self._read,
            "SELECT has_function_privilege(to_regprocedure('host_capacity.pending_certification(uuid)'), 'EXECUTE')",
        )
        if supported[0][0] is not True:
            return
        pending = await asyncio.to_thread(
            self._read, 'SELECT * FROM host_capacity.pending_certification(:tenant)', tenant=tenant,
        )
        for device, run in pending:
            if (tenant, device) in self.devices and await asyncio.to_thread(
                _certification_completed, store, tenant, device, run,
            ):
                await asyncio.to_thread(
                    self._read, 'SELECT host_capacity.release_certification(:tenant, :device, :run)',
                    tenant=tenant, device=device, run=run,
                )


def _certification_completed(store, tenant, device, run):
    # An expired plan or missing owner row cannot prove the collector stopped.
    from hypermesh_service.models import HypermeshJob, HypermeshOnboardingRun
    from hypermesh_service.persist import OWNER_TENANT_SQL
    from hypermesh_service.strix_vulkan import VULKAN_PROTOCOL

    with store._persist.session_factory() as session:
        session.execute(text(OWNER_TENANT_SQL), {'tid': str(tenant)})
        row = HypermeshOnboardingRun
        job = HypermeshJob
        qualification = and_(
            row.manifest['purpose'].as_string() == 'lab-qualification-v1',
            row.state.in_(['passed', 'failed']),
            row.evidence['native']['completed_at'].as_string().is_not(None),
            row.evidence['native']['cleanup_complete'].as_boolean().is_(True),
        )
        certification = and_(
            row.manifest['purpose'].as_string() == 'native-certification-v1',
            row.state.in_(['passed', 'failed']),
            row.evidence['completed_at'].as_string().is_not(None),
            select(job.id).where(
                job.id == row.id, job.tenant_id == tenant, job.device_id == device,
                job.kind == 'compact_cert', job.runtime == VULKAN_PROTOCOL,
                job.status == row.state, job.completed_at == row.completed_at,
                job.result_effects_completed_at.is_not(None),
            ).exists(),
        )
        return session.scalar(select(row.id).where(
            row.tenant_id == tenant, row.device_id == device, row.id == run,
            row.manifest['measurement_protocol'].as_string() == VULKAN_PROTOCOL,
            row.completed_at.is_not(None), or_(qualification, certification),
        )) is not None


def _capacity_released(store, tenant, device, lease):
    """An absent owner row or an uncertain stop must retain the reservation."""
    from hypermesh_service.lease_transactions import closing_capacity_sql
    from hypermesh_service.models import HypermeshJob, HypermeshLease, HypermeshTicket, HypermeshTunnel
    from hypermesh_service.persist import OWNER_TENANT_SQL

    start = select(HypermeshJob.id).where(
        HypermeshJob.tenant_id == tenant, HypermeshJob.lease_id == lease,
        HypermeshJob.kind == 'lease_start',
    )
    ticket = select(HypermeshTicket.lease_id).where(
        HypermeshTicket.tenant_id == tenant, HypermeshTicket.lease_id == lease,
    )
    tunnel = select(HypermeshTunnel.id).where(
        HypermeshTunnel.tenant_id == tenant, HypermeshTunnel.lease_id == lease,
        HypermeshTunnel.status != 'revoked',
    )
    local_close = (
        HypermeshLease.status.in_(['failed', 'refunded', 'ended'])
        & HypermeshLease.activated_at.is_(None)
        & ~start.exists() & ~ticket.exists() & ~tunnel.exists()
    )
    # Fleet self-use leases do not run lease_start/stop. Only a bound,
    # completed result can release them. Expiry alone cannot prove a stop.
    finished_benchmark = (
        HypermeshLease.self_use.is_(True) & (HypermeshLease.status == "ended")
        & HypermeshLease.ended_at.is_not(None)
        & ~start.exists() & ~ticket.exists() & ~tunnel.exists()
        & select(HypermeshJob.id).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.device_id == device,
            HypermeshJob.kind == "compact_cert",
            HypermeshJob.lab_binding["benchmark_lease_id"].as_string() == str(lease),
            HypermeshJob.lab_binding["fleet_plan_id"].as_string()
            == HypermeshLease.creation_intent["fleet_benchmark"]["plan_id"].as_string(),
            or_(HypermeshJob.status == "passed", and_(
                HypermeshJob.status == "failed",
                or_(HypermeshJob.dispatch_skip_reason.like("unbenchable:%"),
                    HypermeshJob.dispatch_skip_reason == "no-timed-benchmark-sample"),
            )),
            HypermeshJob.completed_at.is_not(None),
            HypermeshJob.result_effects_completed_at.is_not(None),
        ).exists()
    )
    stopped = closing_capacity_sql(tenant, device, include_failed=True) & ~start.where(
        HypermeshJob.status == 'pending').exists()
    refund_closed = (
        HypermeshLease.refund_pending.is_(None)
        | (func.jsonb_typeof(HypermeshLease.refund_pending) == 'null')
        | (HypermeshLease.refund_pending['state'].as_string() == 'acknowledged')
    )
    with store._persist.session_factory() as session:
        session.execute(text(OWNER_TENANT_SQL), {'tid': str(tenant)})
        return session.scalar(select(HypermeshLease.id).where(
            HypermeshLease.tenant_id == tenant, HypermeshLease.device_id == device, HypermeshLease.id == lease,
            HypermeshLease.status.in_(['failed', 'refunded', 'ended', 'suspended']),
            refund_closed, local_close | stopped | finished_benchmark,
        )) is not None


async def native_maintenance_clear(store, device):
    """Defer automatic TEST Halo certification when shared maintenance is unknown or active."""
    from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX
    from hypermesh_service.strix_vulkan import VULKAN_HARDWARE_CLASSES

    if (os.environ.get("HYPERMESH_DEPLOYMENT_TIER") != "test"
            or device.class_id not in VULKAN_HARDWARE_CLASSES
            or not device.serial.startswith(SHARED_SERIAL_PREFIX)):
        return True
    authority = store.shared_capacity
    try:
        return (authority is not None and (device.tenant_id, device.id) in authority.devices
                and await authority.maintenance_clear(device.tenant_id, device.id))
    except HTTPException:
        # Capacity discovery or the owner migration may still be pending.
        return False


def authority_for(store, lease):
    authority = store.shared_capacity
    if authority is not None and authority.covers(lease):
        return authority
    if lease.device_id is not None:
        device = store.devices_for(lease.tenant_id).get(lease.device_id)
        if device is not None and device.serial.startswith(SHARED_SERIAL_PREFIX):
            raise HTTPException(503, 'Shared host capacity authority is not configured for this device')
    return None


async def reserve_for_intent(store, lease):
    authority = authority_for(store, lease)
    if authority is not None:
        await authority.reserve(lease)


async def require_shared_reservation(store, lease):
    authority = authority_for(store, lease)
    if authority is not None:
        await authority.require_reservation(lease)


@asynccontextmanager
async def checkout_capacity(store, lease):
    if lease.status is not LeaseStatus.OFFERED:
        yield lease
        return
    authority = authority_for(store, lease)
    if authority is None:
        yield lease
        return
    async with store.payment_callback_lock(lease.tenant_id, lease.id) as acquired:
        if not acquired:
            raise HTTPException(409, 'Lease checkout is being reconciled')
        current = store.lease_by_id(lease.tenant_id, lease.id)
        if current is None or current.device_id != lease.device_id or current.status is not LeaseStatus.OFFERED:
            raise HTTPException(409, 'Lease checkout is no longer offered')
        await authority.require_reservation(current)
        yield current
