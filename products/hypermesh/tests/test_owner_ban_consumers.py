"""Plane route guards enforce the tenant-scoped owner ban contract."""
import uuid

import pytest
from fastapi import HTTPException

from hypermesh_service.interfaces.api.routes import _refuse_banned_device, _refuse_banned_user


@pytest.mark.parametrize("kind", ["device", "user"])
async def test_route_isolates_and_refreshes_owner_bans(kind, owner_bans):
    tenant, other, subject = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    refuse = _refuse_banned_device if kind == "device" else _refuse_banned_user
    ban = (tenant, kind, subject)
    await refuse(tenant, subject)
    owner_bans.add(ban)
    with pytest.raises(HTTPException) as denied:
        await refuse(tenant, subject)
    assert denied.value.status_code == 403
    await refuse(other, subject)
    owner_bans.remove(ban)
    await refuse(tenant, subject)


@pytest.mark.parametrize('kind', ['user', 'device'])
async def test_route_guard_uses_owner_and_preserves_denials(monkeypatch, kind):
    from unittest.mock import AsyncMock
    from hypermesh_service import identity_authority as authority

    tenant, subject = uuid.uuid4(), uuid.uuid4()
    refuse = _refuse_banned_device if kind == 'device' else _refuse_banned_user
    lookup = AsyncMock(return_value=False)
    monkeypatch.setattr(authority, 'subject_banned', lookup)
    await refuse(tenant, subject)
    lookup.assert_awaited_once_with(None, tenant, **{kind + 's': (subject,)})
    lookup.return_value = True
    with pytest.raises(HTTPException) as denied:
        await refuse(tenant, subject)
    assert denied.value.status_code == 403
    lookup.side_effect = HTTPException(503, 'Owner unavailable')
    with pytest.raises(HTTPException) as unavailable:
        await refuse(tenant, subject)
    assert unavailable.value.status_code == 503
