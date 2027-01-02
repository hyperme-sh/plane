from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from hypermesh_service import status_probes as api


def test_worker_scope_and_tenant(monkeypatch):
    tenant = uuid4()
    monkeypatch.setenv("STATUS_SPANOPTICON_TENANT_ID", str(tenant))
    check = Mock()
    monkeypatch.setattr(api, "require_service", check)
    request = Request({"type": "http", "headers": [(b"x-tenant-id", str(tenant).encode())]})
    for action in ("read", "write"):
        assert api.authorize(request, action) == tenant
        check.assert_called_with(request, "svc-status-worker", "spanopticon", f"spanopticon.status.{action}")
    monkeypatch.setenv("STATUS_SPANOPTICON_TENANT_ID", str(uuid4()))
    with pytest.raises(HTTPException) as exc:
        api.authorize(request, "read")
    assert exc.value.status_code == 403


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
