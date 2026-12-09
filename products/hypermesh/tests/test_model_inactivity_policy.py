"""Offline retention-clock and reconciliation contracts; database calls are doubles."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from hypermesh_service.private_models import operations, retention

NOW = datetime(2026, 11, 16, tzinfo=UTC)


def revision(days=365, **overrides):
    return SimpleNamespace(**(dict(id=uuid.uuid4(), owner_sub='owner', state='sealed',
        created_at=NOW-timedelta(days=days), sealed_at=NOW-timedelta(days=days),
        expires_at=NOW-timedelta(days=days)+timedelta(hours=1), retention_hold=False,
        inactivity_anchor_at=None, inactivity_notice_at=None, inactivity_delete_after=None,
        delete_requested_at=None, retain_until=None, scan_state='clean') | overrides))


@pytest.mark.parametrize('age,notice,due', [(334,False,False),(335,True,False),(364,True,False),(365,True,True),(400,True,True)])
def test_notice_does_not_extend_deadline_even_after_missed_sweeps(age,notice,due):
    row=revision(age)
    deadline=retention.record_clock(row,row.sealed_at,NOW)
    assert (row.inactivity_notice_at is not None) is notice
    assert (deadline<=NOW) is due
    old_notice=row.inactivity_notice_at
    retention.record_clock(row,row.sealed_at,NOW+timedelta(seconds=1))
    assert row.inactivity_notice_at==old_notice
    assert row.inactivity_delete_after==row.sealed_at+timedelta(days=365)


def test_renewed_use_resets_notice_but_cannot_extend_account_deadline():
    row=revision()
    retention.record_clock(row,row.sealed_at,NOW)
    anchor=NOW-timedelta(days=1)
    retention.record_clock(row,anchor,NOW)
    assert row.inactivity_notice_at is None
    closure=SimpleNamespace(closed_at=NOW-timedelta(days=89))
    inactive,effective=retention.deadlines(row,anchor,closure)
    assert inactive==anchor+timedelta(days=365)
    assert effective==NOW+timedelta(days=1)
    assert retention.deadlines(row,NOW-timedelta(days=366),closure)[1]<NOW


@pytest.mark.parametrize('age,held,committed,delete',[(364,False,False,False),(365,False,False,True),(400,True,False,False),(400,False,True,False)])
async def test_reconcile_inactivity_preserves_holds_and_commitments(monkeypatch,age,held,committed,delete):
    row=revision(age,retention_hold=held)
    session=SimpleNamespace(get=AsyncMock(return_value=None))
    monkeypatch.setattr(retention,'last_use',AsyncMock(return_value=row.sealed_at))
    check=AsyncMock(return_value=uuid.uuid4() if committed else None)
    monkeypatch.setattr(retention,'commitment',check)
    async def close(*args,**kwargs):row.delete_requested_at=NOW
    closing=AsyncMock(side_effect=close)
    monkeypatch.setattr(operations,'close_revision',closing)
    await operations.reconcile_revision(session,uuid.uuid4(),row,NOW)
    assert closing.await_count==int(delete)
    if delete:assert row.retain_until==NOW
    if held or age<365:check.assert_not_awaited()


async def test_earlier_inactivity_wins_during_account_grace(monkeypatch):
    row=revision(400)
    session=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(closed_at=NOW-timedelta(days=10))))
    monkeypatch.setattr(retention,'last_use',AsyncMock(return_value=row.sealed_at))
    monkeypatch.setattr(retention,'commitment',AsyncMock(return_value=None))
    async def close(*args,**kwargs):row.delete_requested_at=NOW
    closing=AsyncMock(side_effect=close);monkeypatch.setattr(operations,'close_revision',closing)
    await operations.reconcile_revision(session,uuid.uuid4(),row,NOW)
    assert closing.call_args.args[-1]=='inactive_365_days'
    assert row.retain_until==NOW


async def test_deletion_never_skips_grant_margin(monkeypatch):
    row=revision(400,expires_at=NOW+timedelta(minutes=10))
    session=SimpleNamespace(get=AsyncMock(return_value=None))
    monkeypatch.setattr(retention,'last_use',AsyncMock(return_value=row.sealed_at))
    monkeypatch.setattr(retention,'commitment',AsyncMock(return_value=None))
    async def close(*args,**kwargs):row.delete_requested_at=NOW
    monkeypatch.setattr(operations,'close_revision',AsyncMock(side_effect=close))
    await operations.reconcile_revision(session,uuid.uuid4(),row,NOW)
    assert row.retain_until==row.expires_at+timedelta(hours=1)


async def test_last_use_uses_tenant_bound_execution_not_unpaid_offers():
    row=revision(400);tenant=uuid.uuid4();latest=NOW-timedelta(days=1)
    session=SimpleNamespace(scalar=AsyncMock(side_effect=[latest,None]))
    assert await retention.last_use(session,tenant,row,NOW)==latest
    query=session.scalar.call_args_list[0].args[0]
    sql=str(query.compile(dialect=postgresql.dialect()))
    assert 'activated_at IS NOT NULL' in sql
    assert 'hypermesh_leases.tenant_id' in sql and 'hypermesh_model_validations.tenant_id' in sql
    session.scalar=AsyncMock(side_effect=[None,uuid.uuid4()])
    assert await retention.last_use(session,tenant,row,NOW)==NOW


async def test_abandoned_offer_is_bounded_and_commitment_is_locked():
    session=SimpleNamespace(scalar=AsyncMock(return_value=None),scalars=AsyncMock(return_value=[]))
    await retention.commitment(session,uuid.uuid4(),uuid.uuid4(),NOW)
    query=session.scalars.call_args.args[0]
    sql=str(query.compile(dialect=postgresql.dialect()))
    assert 'created_at >' in sql and 'FOR UPDATE' in sql
    assert 'hypermesh_leases.tenant_id' in sql


async def test_new_work_refuses_closed_owner_before_use_query(monkeypatch):
    session=SimpleNamespace(execute=AsyncMock(),get=AsyncMock(return_value=object()))
    use=AsyncMock();monkeypatch.setattr(retention,'last_use',use)
    with pytest.raises(HTTPException,match='closed'):
        await retention.require_new_use(session,uuid.uuid4(),revision())
    use.assert_not_awaited()
    assert 'pg_advisory_xact_lock' in str(session.execute.call_args.args[0])


async def test_new_work_cannot_resurrect_expired_model_between_sweeps(monkeypatch):
    session=SimpleNamespace(execute=AsyncMock(),get=AsyncMock(return_value=None))
    monkeypatch.setattr(retention,'last_use',AsyncMock(return_value=datetime.now(UTC)-timedelta(days=366)))
    with pytest.raises(HTTPException,match='retention deadline'):
        await retention.require_new_use(session,uuid.uuid4(),revision())


@pytest.mark.parametrize('hold,remaining,live,evict,expected', [
    (True,False,False,False,'preservation_hold'),
    (False,True,False,False,'retention_window'),
    (False,False,True,False,'paid_commitment'),
    (False,False,False,True,'host_eviction'),
    (False,False,False,False,None),
])
async def test_cleanup_reports_safety_blocker(hold,remaining,live,evict,expected):
    row=revision(state='deleting',retention_hold=hold,delete_requested_at=NOW-timedelta(days=1),
        retain_until=NOW+timedelta(seconds=1) if remaining else NOW, sealed_files=[{}])
    session=SimpleNamespace(scalar=AsyncMock(side_effect=[uuid.uuid4() if live else None,uuid.uuid4() if evict else None]))
    assert await operations.deletion_blocker(session,uuid.uuid4(),row,NOW)==expected


@pytest.mark.parametrize('committed,expected', [(True,'lease_commitment'),(False,'pending_reconciliation')])
async def test_overdue_unrequested_cleanup_reports_actual_delay(monkeypatch,committed,expected):
    check=AsyncMock(return_value=uuid.uuid4() if committed else None)
    monkeypatch.setattr(retention,'commitment',check)
    assert await operations.cleanup_status(object(),uuid.uuid4(),revision(),NOW,NOW,'retention_window')==expected
    assert check.call_args.kwargs=={'lock':False}


async def test_cleanup_status_explains_grant_margin_without_changing_eligibility():
    row=revision(delete_requested_at=NOW,expires_at=NOW)
    assert await operations.cleanup_status(object(),uuid.uuid4(),row,NOW,NOW,'retention_window')=='grant_expiry_margin'
    assert await operations.cleanup_status(object(),uuid.uuid4(),row,NOW,NOW,'preservation_hold')=='preservation_hold'


@pytest.mark.parametrize('remaining,contract_remaining,protected', [(600,None,True),(-1,None,False),(600,-1,False)])
@pytest.mark.parametrize('lock',[True,False])
async def test_billing_offer_uses_frozen_checkout_deadline(remaining,contract_remaining,protected,lock):
    offer=SimpleNamespace(id=uuid.uuid4(),billing_record_id=uuid.uuid4(),
        created_at=NOW-timedelta(minutes=10),
        creation_intent={'checkout_expires_at':(NOW+timedelta(seconds=remaining)).isoformat()},
        contract_until=None if contract_remaining is None else NOW+timedelta(seconds=contract_remaining))
    session=SimpleNamespace(scalar=AsyncMock(return_value=None),scalars=AsyncMock(return_value=[offer]))
    result=await retention.commitment(session,uuid.uuid4(),uuid.uuid4(),NOW,lock=lock)
    assert result==(offer.id if protected else None)
    for call in (session.scalar.call_args,session.scalars.call_args):
        sql=str(call.args[0].compile(dialect=postgresql.dialect()))
        assert ('FOR UPDATE' in sql) is lock


async def test_billing_offer_legacy_checkout_uses_owner_default(monkeypatch):
    monkeypatch.setenv('PAYMENT_LEASE_CHECKOUT_TIMEOUT_SECONDS','1800')
    offer=SimpleNamespace(id=uuid.uuid4(),billing_record_id=uuid.uuid4(),
        created_at=NOW-timedelta(minutes=10),creation_intent={},contract_until=None)
    session=SimpleNamespace(scalar=AsyncMock(return_value=None),scalars=AsyncMock(return_value=[offer]))
    assert await retention.commitment(session,uuid.uuid4(),uuid.uuid4(),NOW)==offer.id
