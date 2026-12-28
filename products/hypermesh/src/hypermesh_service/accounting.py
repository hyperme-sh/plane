"""Neutral lease accounting; authenticated owner admission supplies every scope."""
import asyncio
from contextlib import nullcontext
from dataclasses import asdict
from datetime import UTC, datetime
import os

from fastapi import HTTPException
from controlplane_accounting import AccountingError, Mutation, Quantity, Scope, organization_scope
from controlplane_accounting.config import configured_backend
from hypermesh_service.database_budget import ACCOUNTING_CONNECTIONS

RECOVERY_MARGIN_SECONDS = 3600


class LeaseAccounting:
    def __init__(self, backend, *, mode):
        if mode not in ('internal','none','http'):
            raise ValueError('Unknown accounting backend')
        self.backend, self.mode = backend, mode
        self._connection = nullcontext() if mode == 'http' else asyncio.Semaphore(ACCOUNTING_CONNECTIONS)

    async def _call(self, operation, *args, **kwargs):
        # The local backend opens one connection per operation. Keep this bound
        # at the Plane boundary so the shared accounting snapshot stays intact.
        async with self._connection:
            return await operation(*args, **kwargs)

    @staticmethod
    def scope(lease):
        if (lease.accounting_backend or '').startswith('org:'):
            if lease.renter_organization_id is None:
                raise HTTPException(503,'Original organization quota binding is required')
            return organization_scope(str(lease.tenant_id),str(lease.renter_organization_id))
        return Scope(str(lease.tenant_id),str(lease.renter_user_id))

    @staticmethod
    def resource(lease):
        return 'lease:'+str(lease.id)

    def mutation(self, lease, operation):
        return Mutation(self.scope(lease),'lease.'+str(lease.id)+'.'+operation)

    def bound(self, lease):
        if (lease.accounting_backend or '').removeprefix('org:') != self.mode or not lease.accounting_ref or not lease.accounting_quantity:
            raise HTTPException(503,'Original accounting backend is required')
        quantity = Quantity(**lease.accounting_quantity)
        if quantity != Quantity(lease.reserved_hours * 3600000, 'milliseconds'):
            raise HTTPException(409, 'Accounting quantity differs from the lease')
        return quantity

    async def reserve(self, lease):
        quantity=Quantity(lease.reserved_hours*3600000,'milliseconds')
        try:
            capabilities=await self._call(self.backend.capabilities, self.scope(lease))
            if (lease.accounting_backend or '').startswith('org:') and not capabilities.reference_entitlements:
                raise AccountingError('unsupported')
            required={'quote','reserve','commit','release','record_usage','entitlement'}
            if not required <= set(capabilities.operations) or quantity.unit not in capabilities.units:
                raise AccountingError('unsupported')
            quote=await self._call(self.backend.quote, self.mutation(lease,'quote'),self.resource(lease),quantity)
            reservation=await self._call(self.backend.reserve, self.mutation(lease,'reserve'),quote.quote_id,quantity)
            minimum=int(datetime.now(UTC).timestamp())+lease.reserved_hours*3600+RECOVERY_MARGIN_SECONDS
            if reservation.expires_at < minimum:
                bound = lease.model_copy(update={'accounting_ref':reservation.reservation_id,
                    'accounting_quantity':asdict(quantity), 'accounting_backend':lease.accounting_backend,
                    'accounting_expires_at':reservation.expires_at})
                await self.finish(bound, stopped_at=lease.created_at)
                raise AccountingError('expired')
            entitlement=await self.entitlement(lease, reservation.reservation_id)
            if not entitlement.allowed or entitlement.resource!=self.resource(lease) or entitlement.expires_at<=int(datetime.now(UTC).timestamp()):
                raise AccountingError('forbidden')
            return {'accounting_ref':reservation.reservation_id,'accounting_quantity':asdict(quantity),
                    'accounting_expires_at':reservation.expires_at,'accounting_backend':lease.accounting_backend}
        except AccountingError as exc:
            raise HTTPException(exc.status_code,'Accounting '+exc.code) from None

    async def entitlement(self, lease, reference):
        args={'reference':reference} if (lease.accounting_backend or '').startswith('org:') else {}
        return await self._call(self.backend.entitlement, self.scope(lease),self.resource(lease),**args)

    async def cancel_pending(self, lease):
        if (lease.accounting_backend or '').removeprefix('org:') != self.mode:
            raise HTTPException(503,'Original accounting backend is required')
        quantity=Quantity(**lease.accounting_quantity)
        try:
            quote=await self._call(self.backend.quote, self.mutation(lease,'quote'),self.resource(lease),quantity)
            reservation=await self._call(self.backend.reserve, self.mutation(lease,'reserve'),quote.quote_id,quantity)
        except AccountingError as exc:
            if exc.code in ('expired','not_found','quota_exceeded'):
                return  # No prior reservation can be hidden by these results: replay precedes expiry/quota.
            raise HTTPException(exc.status_code,'Accounting '+exc.code) from None
        if reservation.expires_at<=int(datetime.now(UTC).timestamp()):
            return  # Expired unused capacity is unavailable to every consumer.
        bound=lease.model_copy(update={'accounting_ref':reservation.reservation_id,
            'accounting_expires_at':reservation.expires_at})
        await self.finish(bound,stopped_at=lease.created_at)

    async def authorize(self, lease):
        self.bound(lease)
        minimum=int(datetime.now(UTC).timestamp())+lease.reserved_hours*3600+RECOVERY_MARGIN_SECONDS
        if lease.accounting_expires_at is None or lease.accounting_expires_at<minimum:
            raise HTTPException(410,'Accounting reservation cannot cover the work window')
        try:
            entitlement=await self.entitlement(lease, lease.accounting_ref)
            if not entitlement.allowed or entitlement.resource!=self.resource(lease) or entitlement.expires_at<=int(datetime.now(UTC).timestamp()):
                raise AccountingError('forbidden')
        except AccountingError as exc:
            raise HTTPException(exc.status_code,'Accounting '+exc.code) from None

    async def finish(self, lease, *, stopped_at):
        quantity=self.bound(lease)
        delivered=0
        if lease.activated_at is not None:
            if stopped_at.tzinfo is None or lease.activated_at.tzinfo is None:
                raise HTTPException(409,'Accounting delivery clock is not timezone aware')
            end=min(stopped_at,lease.contract_until) if lease.contract_until else stopped_at
            elapsed=end-lease.activated_at
            # Integer milliseconds; no float monetary or unit conversion.
            delivered=max(0,min(quantity.amount,(elapsed.days*86400+elapsed.seconds)*1000+elapsed.microseconds//1000))
        consumed=Quantity(delivered,quantity.unit)
        try:
            await self._call(self.backend.record_usage, self.mutation(lease,'usage'),'lease.wall_time',self.resource(lease),consumed)
            try:
                await self._call(self.backend.commit, self.mutation(lease,'commit'),lease.accounting_ref,consumed)
            except AccountingError as exc:
                if exc.code != 'expired':
                    raise
                # Successful mutations replay before expiry. This allocation
                # was never committed; retain the measured debt for operators.
                return {'status':'expired_unfunded', 'unfunded_quantity':asdict(consumed)}
            try:
                await self._call(self.backend.release, self.mutation(lease,'release'),lease.accounting_ref,Quantity(quantity.amount-delivered,quantity.unit))
            except AccountingError as exc:
                if exc.code != 'expired':
                    raise
                # Commit is confirmed; expiry already returned unused capacity.
            capabilities=await self._call(self.backend.capabilities, self.scope(lease))
            if 'settle' in capabilities.operations:
                settlement = await self._call(self.backend.settle, self.mutation(lease,'settle'),self.resource(lease))
                if settlement.status != 'accepted':
                    raise AccountingError('unavailable')
        except AccountingError as exc:
            raise HTTPException(exc.status_code,'Accounting '+exc.code) from None


def for_lease(store, lease):
    if lease.accounting_ref is None:return None
    accounting=getattr(store,'accounting',None)
    if accounting is None:raise HTTPException(503,'Original accounting backend is required')
    accounting.bound(lease)
    return accounting


def accounting_database_url(config, default=None):
    fallback = (config.get('DATABASE_URL') or default or '').replace(
        'postgresql+psycopg://', 'postgresql://',
    ).replace('postgresql+asyncpg://', 'postgresql://')
    return config.get('ACCOUNTING_DATABASE_URL', fallback)


def configured(config=None, *, database_url=None):
    env=dict(os.environ if config is None else config)
    mode=env.get('ACCOUNTING_BACKEND','internal')
    env['ACCOUNTING_DATABASE_URL'] = accounting_database_url(env, database_url)
    env.setdefault('ACCOUNTING_RESERVATION_TTL_SECONDS',str(32*86400))
    backend=configured_backend(env,authorize=lambda scope,operation:operation!='grant',units=('milliseconds', 'tokens') if mode == 'internal' else ('milliseconds',))
    return LeaseAccounting(backend,mode=mode)
