from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt
from hypermesh_service import status_probes as api


def credential(tenant, scope, purpose="service", header=None):
    jwt = mint_api_key_session_jwt(key_record_id=uuid4(), tenant_id=tenant,
                                   scopes=[scope], purpose=purpose)
    return Request({"type": "http", "headers": [
        (b"authorization", f"Bearer {jwt}".encode()),
        (b"x-tenant-id", str(header or tenant).encode()),
    ]})


def test_exchange_purpose_scope_and_tenant():
    tenant = uuid4()
    scope = "status:probes:read"
    request = credential(tenant, scope)
    assert api.authorize(request, "read") == tenant
    assert api.authorize(credential(tenant, "status:probes:write"), "write") == tenant
    for invalid, action in [
        (request, "write"),
        (credential(tenant, scope, header=uuid4()), "read"),
        (credential(tenant, scope, purpose="renter"), "read"),
        (credential(tenant, scope + "-other"), "read"),
    ]:
        with pytest.raises(HTTPException) as exc:
            api.authorize(invalid, action)
        assert exc.value.status_code in (401, 403)


def sample():
    return {"timestamp": datetime.now(UTC).isoformat(), "latencyMs": 20,
            "httpStatus": 200, "ok": True, "status": "operational", "errorCategory": "none"}


def test_complete_bounded_batch_only():
    probes = {key: sample() for key in api.SERVICES}
    for patch in [{"body": "not permitted"}, {"latencyMs": -1},
                  {"timestamp": datetime.now(UTC) - timedelta(hours=2)}]:
        with pytest.raises(ValidationError):
            api.Batch(probes={**probes, "erp": {**sample(), **patch}})
    with pytest.raises(ValidationError):
        api.Batch(probes={"erp": sample()})


def test_retry_slot_and_read_window():
    db = Mock()
    tenant = uuid4()
    batch = api.Batch(probes={key: sample() for key in api.SERVICES})
    for _ in range(2):
        api.save(db, tenant, batch)
    first, prune, retry, _ = db.execute.call_args_list
    assert first.args[1] == retry.args[1]
    assert "ON CONFLICT (tenant_id, slot)" in str(first.args[0])
    assert "excluded.observed_at >" in str(first.args[0])
    assert "interval '24 hours'" in str(prune.args[0])
    db.scalars.return_value.all.return_value = [dict.fromkeys(api.SERVICES, n) for n in (2, 1)]
    assert api.history(db, tenant)["history"]["erp"] == [1, 2]
    query, params = db.scalars.call_args.args
    assert "LIMIT 288" in str(query) and "interval '24 hours'" in str(query)
    assert params == {"tenant": tenant}
