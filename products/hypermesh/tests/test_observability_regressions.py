from host_fixture import FYBER_AGX_DEVICE_ID
"""Regression coverage for diagnostics missing from deployed service logs."""
import io
import logging
from datetime import UTC, datetime

from hypermesh_service import app as app_module
from hypermesh_service.fleet_health import heartbeat_metrics_snapshot
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


def test_heartbeat_metrics_include_enrolled_host():
    store = new_seeded_store()
    tenant = MARKETPLACE_TENANT_ID
    seen = datetime.now(UTC)
    device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID]
    store.devices_for(tenant)[device.id] = device.model_copy(update={
        "enrolled": True, "last_heartbeat_at": seen,
    })
    snapshot = heartbeat_metrics_snapshot(store)
    assert snapshot[str(device.id)] == (seen.timestamp(), 180.0)


def test_service_info_reaches_console_without_enabling_debug(monkeypatch):
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    service = logging.getLogger("hypermesh_service")
    child = logging.getLogger("hypermesh_service.leases")
    monkeypatch.setattr(app_module, "configure_logging", lambda: None)
    monkeypatch.setattr(logging.getLogger("api"), "handlers", [handler])
    monkeypatch.setattr(service, "handlers", [])
    monkeypatch.setattr(service, "level", logging.WARNING)
    monkeypatch.setattr(service, "propagate", True)
    monkeypatch.setattr(child, "level", logging.NOTSET)
    monkeypatch.setattr(child, "handlers", [])
    monkeypatch.setattr(child, "propagate", True)
    monkeypatch.setattr(child, "disabled", False)
    app_module._configure_service_logging()
    child.info("renter host eligibility empty")
    child.debug("debug details")
    assert output.getvalue() == "renter host eligibility empty\n"
    assert service.propagate is True
