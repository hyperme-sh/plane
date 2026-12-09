"""Lease lifecycle audit is durable and exportable. No prompt body."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import (
    LEASE_AUDIT_KEYS,
    Lease,
    LeaseKind,
    LeaseStatus,
    sanitize_lease_audit_payload,
)
from hypermesh_service.leases import export_lease_audit, record_lease_audit
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


def _p2_lease(store) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.OFFERED,
        renter_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        class_id="agx-orin-64",
        catalog_id=CATALOG_LLAMA_8B,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def test_lease_audit_survives_new_store_session():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    lease = _p2_lease(first)
    record_lease_audit(first, lease)
    lease = lease.model_copy(update={"status": LeaseStatus.PAID})
    record_lease_audit(first, lease)
    bounced = new_seeded_store(session)
    rows = export_lease_audit(bounced, MARKETPLACE_TENANT_ID, lease.id)
    assert [row["status"] for row in rows] == ["offered", "paid"]
    assert rows[0]["lease_id"] == str(lease.id)
    assert rows[0]["catalog_id"] == CATALOG_LLAMA_8B


def test_lease_audit_export_drops_prompt_shaped_reason():
    store = new_seeded_store()
    lease = _p2_lease(store)
    record_lease_audit(store, lease, reason="secret prompt must never be exported")
    rows = export_lease_audit(store, MARKETPLACE_TENANT_ID, lease.id)
    assert rows[0]["reason"] == ""
    assert "secret prompt" not in str(rows)
    cleaned = sanitize_lease_audit_payload(
        {**rows[0], "prompt": "secret prompt", "messages": ["secret prompt"]}
    )
    assert set(cleaned) <= LEASE_AUDIT_KEYS
    assert "prompt" not in cleaned
    assert "messages" not in cleaned


@pytest.mark.asyncio
async def test_unknown_lease_audit_is_404(http_client, tenant_headers):
    missing = await http_client.get(
        f"/api/v1/hypermesh/leases/{uuid.uuid4()}/audit",
        headers=tenant_headers,
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_lease_reads_are_private_within_one_tenant(app, http_client):
    from conftest import tenant_session_headers

    lease = _p2_lease(app.state.hm_store)
    owner = tenant_session_headers(lease.tenant_id, sub=str(lease.renter_user_id))
    neighbor = tenant_session_headers(lease.tenant_id, sub=str(uuid.uuid4()))
    tenant_only = {"X-Tenant-ID": str(lease.tenant_id)}
    base = "/api/v1/hypermesh/leases"
    for headers, visible in [(owner, True), (neighbor, False)]:
        response = await http_client.get(base, headers=headers)
        assert response.status_code == 200
        assert (str(lease.id) in [row["id"] for row in response.json()]) == visible
    assert (await http_client.get(base, headers=tenant_only)).status_code == 401
    for suffix in ("", "/audit", "/receipt-provenance"):
        path = f"{base}/{lease.id}{suffix}"
        assert (await http_client.get(path, headers=neighbor)).status_code == 404
        assert (await http_client.get(path, headers=owner)).status_code == 200
