"""Closure policy boundaries can be checked without a storage service."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from hypermesh_service.private_models import operations


@pytest.mark.parametrize('elapsed,held,live,delete', [
    (timedelta(days=90)-timedelta(microseconds=1),False,False,False),
    (timedelta(days=90),False,False,True),
    (timedelta(days=91),False,False,True),
    (timedelta(days=90),True,False,False),
    (timedelta(days=90),False,True,False),
])
async def test_account_retention_preserves_the_exact_grace_period_and_commitments(monkeypatch,elapsed,held,live,delete):
    now=datetime.now(UTC)
    tenant=uuid.uuid4()
    row=SimpleNamespace(id=uuid.uuid4(),retention_hold=held,
                        expires_at=now-timedelta(days=89),delete_requested_at=None)
    closure=SimpleNamespace(closed_at=now-elapsed)
    session=SimpleNamespace(scalar=AsyncMock(return_value=uuid.uuid4() if live else None), scalars=AsyncMock(return_value=[]))
    async def record_delete(*args,**kwargs):
        row.delete_requested_at=now
    closing=AsyncMock(side_effect=record_delete)
    monkeypatch.setattr(operations,'close_revision',closing)
    await operations.retain_closed_owner_revision(session,tenant,row,closure,now)
    if delete:
        closing.assert_awaited_once_with(session,tenant,row,'operations','account_closed_90_days',delete=True)
        assert row.retain_until==now  # no additional thirty-day delay
    else:
        closing.assert_not_awaited()
    if held or elapsed<timedelta(days=90):
        session.scalar.assert_not_awaited()


async def test_expiring_grant_margin_survives_account_retention(monkeypatch):
    now=datetime.now(UTC)
    row=SimpleNamespace(id=uuid.uuid4(),retention_hold=False,
                        expires_at=now+timedelta(minutes=15),delete_requested_at=now)
    session=SimpleNamespace(scalar=AsyncMock(return_value=None), scalars=AsyncMock(return_value=[]))
    monkeypatch.setattr(operations,'close_revision',AsyncMock())
    await operations.retain_closed_owner_revision(session,uuid.uuid4(),row,
                                                  SimpleNamespace(closed_at=now-timedelta(days=90)),now)
    assert row.retain_until==row.expires_at+timedelta(hours=1)


@pytest.mark.parametrize('state', ['revoked','deleting'])
async def test_old_revocation_work_is_retried_even_when_account_retention_is_held(monkeypatch,state):
    now=datetime.now(UTC)
    tenant=uuid.uuid4()
    row=SimpleNamespace(id=uuid.uuid4(),owner_sub='owner',state=state,
                        scan_state='clean',inspection=None,retention_hold=True)
    session=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(closed_at=now-timedelta(days=91))))
    work=AsyncMock()
    closing=AsyncMock()
    monkeypatch.setattr(operations,'close_work',work)
    monkeypatch.setattr(operations,'close_revision',closing)
    await operations.reconcile_revision(session,tenant,row,now)
    work.assert_awaited_once_with(session,tenant,row)
    closing.assert_not_awaited()


@pytest.mark.parametrize('state,sealed,expiry,allowed', [
    ('deleting',False,-2,True),('deleting',False,0,False),
    ('deleting',True,-2,False),('sealed',True,-2,False),
    ('revoked',False,-2,False),('deleted',False,-2,False),
    ('uploading',False,-2,True),('aborted',False,-2,True),
])
def test_staged_cleanup_classifies_closed_unsealed_uploads_with_grant_margin(state,sealed,expiry,allowed):
    now=datetime.now(UTC)
    row=SimpleNamespace(state=state,sealed_files=[{}] if sealed else [],expires_at=now+timedelta(hours=expiry))
    assert operations.staged_cleanup_state(row,now) is allowed
