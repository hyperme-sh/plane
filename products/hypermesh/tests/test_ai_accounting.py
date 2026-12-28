"""Deterministic owner contracts; no database, HTTP server or shared resources."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import uuid

import httpx
import pytest
from controlplane_accounting import AccountingError, Scope, Quantity, Mutation
from controlplane_accounting.backends import InternalBackend, NoneBackend
from hypermesh_service.ai_accounting import InferenceAccounting

S = Scope('tenant-a', 'renter-a')


class Repository:
    def __init__(self): self.rows = {}; self.lock = asyncio.Lock()
    @asynccontextmanager
    async def transaction(self, scope):
        async with self.lock:
            row = deepcopy(self.rows.get(scope, {}))
            yield row
            self.rows[scope] = row


class Journal:
    def __init__(self): self.rows = {}; self.lock = asyncio.Lock()
    async def create(self, scope, key, initial):
        async with self.lock:
            return deepcopy(self.rows.setdefault((scope, key), deepcopy(initial)))
    async def read(self, scope, key):
        try: return deepcopy(self.rows[scope, key])
        except KeyError: raise AccountingError('not_found') from None
    async def transition(self, scope, key, expected, update, *, strict=False):
        async with self.lock:
            row = self.rows[scope, key]
            if row['stage'] == expected: row.update(deepcopy(update))
            elif strict: raise AccountingError('conflict')
            return deepcopy(row)


async def owner(cls=InternalBackend, amount=100):
    backend = cls(Repository(), authorize=lambda scope, operation: scope == S, units=('tokens',))
    await backend.grant(Mutation(S, 'grant'), Quantity(amount, 'tokens'))
    return InferenceAccounting(backend, Journal(), mode='none' if cls is NoneBackend else 'internal', input_limits={'a':32,'model-a':32,'model-b':32})


@pytest.mark.asyncio
@pytest.mark.parametrize('cls', [InternalBackend, NoneBackend])
async def test_partial_measurement_and_replay_are_independent_of_completion(cls, monkeypatch):
    service = await owner(cls)
    key = uuid.uuid4()
    first = await service.prepare(S, key, model='model-a', prompt='hello', max_tokens=10)
    assert first['quantity'] == {'amount':42, 'unit':'tokens'}
    await service.claim(S, key)
    await service.measured(S, key, text='partial', input_tokens=2, output_tokens=3)
    original = service.backend.release
    async def unavailable(*args): raise AccountingError('unavailable')
    monkeypatch.setattr(service.backend, 'release', unavailable)
    with pytest.raises(AccountingError, match='unavailable'): await service.finish(S, key)
    assert len(await service.backend.usage(S)) == 1
    assert (await service.journal.read(S, key))['stage'] == 'measured'
    monkeypatch.setattr(service.backend, 'release', original)
    replica = InferenceAccounting(service.backend, service.journal, mode=service.mode, input_limits=service.input_limits)
    result = await replica.finish(S, key)
    assert await replica.finish(S, key) == result
    assert len(await service.backend.usage(S)) == 1
    balance = await service.backend.balance(S, 'tokens')
    assert balance.consumed.amount == 5 and balance.reserved.amount == 0
    assert await replica.prepare(S, key, model='model-a', prompt='hello', max_tokens=10) == result
    with pytest.raises(AccountingError, match='conflict'):
        await replica.prepare(S, key, model='model-b', prompt='hello', max_tokens=10)


@pytest.mark.asyncio
async def test_competing_claims_and_unknown_provider_outcome_never_repeat_work():
    service = await owner(); key = uuid.uuid4()
    await service.prepare(S, key, model='a', prompt='hello', max_tokens=10)
    results = await asyncio.gather(service.claim(S, key), service.claim(S, key), return_exceptions=True)
    assert sum(isinstance(x, AccountingError) for x in results) == 1
    # A crash, provider disconnect, or cancelled read before authoritative usage
    # leaves an unknown outcome. A replay cannot silently charge zero or call again.
    with pytest.raises(AccountingError, match='conflict'): await service.claim(S, key)
    with pytest.raises(AccountingError, match='conflict'): await service.finish(S, key)
    with pytest.raises(AccountingError, match='not_found'):
        await service.journal.read(Scope('other', 'renter-a'), key)


@pytest.mark.asyncio
async def test_budget_outage_and_model_specific_entitlement(monkeypatch):
    service = await owner(amount=1)
    with pytest.raises(AccountingError, match='quota_exceeded'):
        await service.prepare(S, uuid.uuid4(), model='a', prompt='hello', max_tokens=10)
    service = await owner()
    async def unavailable(*args): raise AccountingError('unavailable')
    monkeypatch.setattr(service.backend, 'quote', unavailable)
    with pytest.raises(AccountingError, match='unavailable'):
        await service.prepare(S, uuid.uuid4(), model='a', prompt='hello', max_tokens=10)
    assert not (await service.backend.entitlement(S, service.resource('other-model'))).allowed


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [-1, True, 1.5, 2**63, '1'])
async def test_measured_counts_reject_coercion_overflow_and_negative(bad):
    service = await owner(); key = uuid.uuid4()
    await service.prepare(S, key, model='a', prompt='hello', max_tokens=10)
    await service.claim(S, key)
    with pytest.raises(AccountingError):
        await service.measured(S, key, text='x', input_tokens=bad, output_tokens=1)
    assert (await service.journal.read(S, key))['stage'] == 'running'


@pytest.mark.asyncio
async def test_usage_cannot_exceed_the_reserved_cap():
    service = await owner(); key = uuid.uuid4()
    await service.prepare(S, key, model='a', prompt='hello', max_tokens=10)
    await service.claim(S, key)
    await service.measured(S, key, text='x', input_tokens=40, output_tokens=10)
    result = await service.finish(S, key)
    assert result['result']['outcome'] == 'usage_exceeded_bound'
    assert result['unfunded_tokens'] == 8
    usage, = await service.backend.usage(S)
    assert usage.quantity.amount == 50
    assert (await service.backend.balance(S, 'tokens')).consumed.amount == 42


@pytest.mark.asyncio
async def test_short_prompt_reserves_the_configured_full_chat_bound():
    service = await owner(); key = uuid.uuid4()
    row = await service.prepare(S, key, model='a', prompt='a', max_tokens=1)
    assert row['quantity']['amount'] == 33
    await service.claim(S, key)
    await service.measured(S, key, text='x', input_tokens=8, output_tokens=1)
    assert (await service.finish(S, key))['result']['outcome'] == 'complete'


@pytest.mark.asyncio
async def test_recovery_uses_frozen_bound_after_operator_configuration_changes():
    service=await owner();key=uuid.uuid4()
    await service.prepare(S,key,model='a',prompt='hello',max_tokens=10)
    await service.claim(S,key)
    await service.measured(S,key,text='done',input_tokens=2,output_tokens=3)
    service.input_limits={}
    row=await service.prepare(S,key,model='a',prompt='hello',max_tokens=10)
    assert row['input_limit']==32
    assert (await service.finish(S,key))['stage']=='complete'


@pytest.mark.asyncio
async def test_denied_entitlement_releases_capacity_and_cannot_be_reused(monkeypatch):
    from dataclasses import replace
    service=await owner();key=uuid.uuid4()
    original=service.backend.entitlement
    async def denied(*args):return replace(await original(*args),allowed=False)
    monkeypatch.setattr(service.backend,'entitlement',denied)
    with pytest.raises(AccountingError,match='forbidden'):
        await service.prepare(S,key,model='a',prompt='hello',max_tokens=10)
    assert (await service.journal.read(S,key))['stage']=='cancelled'
    assert (await service.backend.balance(S,'tokens')).reserved.amount==0
    monkeypatch.setattr(service.backend,'entitlement',original)
    with pytest.raises(AccountingError,match='forbidden'):
        await service.prepare(S,key,model='a',prompt='hello',max_tokens=10)


@pytest.mark.asyncio
@pytest.mark.parametrize('committed',[False,True])
async def test_measured_expiry_becomes_terminal_with_explicit_debt(monkeypatch,committed):
    service=await owner();key=uuid.uuid4()
    clock=[__import__('time').time()]
    service.backend.clock=lambda:int(clock[0])
    row=await service.prepare(S,key,model='a',prompt='hello',max_tokens=10)
    await service.claim(S,key)
    await service.measured(S,key,text='done',input_tokens=2,output_tokens=3)
    if committed:
        await service.backend.commit(Mutation(S,f'inference.{key}.commit'),row['accounting_ref'],Quantity(5,'tokens'))
    clock[0]+=4000
    result=await service.finish(S,key)
    assert result['stage']=='complete'
    assert result['unfunded_tokens']==(0 if committed else 5)
    assert len(await service.backend.usage(S))==1
    assert await service.finish(S,key)==result


@pytest.mark.asyncio
async def test_org_quota_is_shared_but_journals_and_old_intents_stay_actor_private():
    from controlplane_accounting import organization_scope
    tenant, org = str(uuid.uuid4()), str(uuid.uuid4())
    quota = organization_scope(tenant, org)
    raw = InternalBackend(Repository(), authorize=lambda scope, operation: True)
    base = InferenceAccounting(raw, Journal(), mode='internal', input_limits={'a': 4})
    await raw.grant(Mutation(quota, 'grant'), Quantity(30, 'tokens'))
    key = uuid.uuid4()
    for actor in ('first', 'second'):
        scope = Scope(tenant, actor)
        bound = base.for_organization(scope, org, key)
        row = await bound.prepare(scope, key, model='a', prompt=actor, max_tokens=5)
        assert row['organization_id'] == org and row['mode'] == 'org:internal'
        with pytest.raises(AccountingError, match='conflict'):
            await base.claim(scope, key)
        with pytest.raises(AccountingError, match='conflict'):
            await base.for_organization(scope, str(uuid.uuid4()), key).claim(scope, key)
        await bound.claim(scope, key)
        await bound.measured(scope, key, text=actor, input_tokens=2, output_tokens=3)
        await bound.finish(scope, key)
        assert (await bound.finish(scope, key))['result']['text'] == actor
        assert (await raw.balance(scope, 'tokens')).consumed.amount == 0
    assert (await raw.balance(quota, 'tokens')).consumed.amount == 10
    assert len(base.journal.rows) == 2
    # Historical actor requests do not acquire an org binding during recovery.
    actor = Scope(tenant, 'historical')
    await raw.grant(Mutation(actor, 'grant'), Quantity(20, 'tokens'))
    await base.prepare(actor, key, model='a', prompt='old', max_tokens=5)
    base.journal.rows[actor, key].pop('organization_id')
    await base.claim(actor, key)
    await base.measured(actor, key, text='old', input_tokens=1, output_tokens=1)
    await base.finish(actor, key)
    assert (await raw.balance(actor, 'tokens')).consumed.amount == 2
    assert (await raw.balance(quota, 'tokens')).consumed.amount == 10


@pytest.mark.asyncio
async def test_old_http_capability_is_refused_before_organization_allocation():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from controlplane_accounting import Capabilities
    tenant, org = str(uuid.uuid4()), str(uuid.uuid4())
    scope=Scope(tenant,'actor')
    from controlplane_accounting import organization_scope
    quota=organization_scope(tenant,org)
    raw=SimpleNamespace(capabilities=AsyncMock(return_value=Capabilities(quota,('tokens',),
        ('quote','reserve','commit','release','record_usage','entitlement'))),quote=AsyncMock(),reserve=AsyncMock())
    base=InferenceAccounting(raw,Journal(),mode='http',model_resources={'a':'listing:'+str(uuid.uuid4())},input_limits={'a':4})
    key=uuid.uuid4();bound=base.for_organization(scope,org,key)
    with pytest.raises(AccountingError,match='unsupported'):
        await bound.prepare(scope,key,model='a',prompt='hello',max_tokens=5)
    raw.quote.assert_not_awaited();raw.reserve.assert_not_awaited()
    assert (await base.journal.read(scope,key))['stage']=='pending'
