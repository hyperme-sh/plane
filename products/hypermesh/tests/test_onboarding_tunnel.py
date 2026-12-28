"""Inactive tunnel allocation, retry identity and gateway-key isolation."""
import base64
import hashlib
import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from hypermesh_service import onboarding_tunnel as onboarding
from hypermesh_service.host_onboarding import OnboardingCheck
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.tunnels import generate_wg_keypair


def fixtures():
    device = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), host_org_id=uuid.uuid4(),
        wg_public_key=base64.b64encode(secrets.token_bytes(32)).decode(),
        sell_state="paused", path_b_state="uncertified", loaded_instance_state="none",
        loaded_catalog_id=None, lab=False)
    gateway = SimpleNamespace(id=uuid.uuid4(), wg_public_key=generate_wg_keypair()[1])
    return device, gateway


def test_idle_allocation_reuses_peer_and_gateway_key_without_lease():
    device, gateway = fixtures()
    first, created = onboarding.idle_peer(device, gateway, [])
    assert created and first.lease_id is None and not first.ack_applied
    assert first.peer_public_key == device.wg_public_key and first.peer_private_key is None
    again, created = onboarding.idle_peer(device, gateway, [first])
    assert again is first and not created
    another, _ = fixtures()
    second, _ = onboarding.idle_peer(another, gateway, [first])
    assert second.server_public_key == first.server_public_key
    assert second.server_private_key == first.server_private_key
    assert second.client_address != first.client_address


@pytest.mark.parametrize("change", ["lease", "peer", "gateway", "duplicate", "keys", "exhausted"])
def test_conflicts_never_replace_existing_peer(change):
    device, gateway = fixtures()
    peer, _ = onboarding.idle_peer(device, gateway, [])
    rows = [peer]
    if change == "lease":
        peer.lease_id = uuid.uuid4()
    elif change == "peer":
        peer.peer_public_key = "changed"
    elif change == "gateway":
        peer.assigned_gateway_id = uuid.uuid4()
    elif change == "duplicate":
        rows.append(peer)
    elif change == "keys":
        other, _ = fixtures()
        other_peer, _ = onboarding.idle_peer(other, gateway, [])
        other_peer.server_public_key = generate_wg_keypair()[1]
        rows.append(other_peer)
    else:
        rows = [SimpleNamespace(status="allocated", device_id=uuid.uuid4(),
            assigned_gateway_id=gateway.id, server_private_key=peer.server_private_key,
            server_public_key=peer.server_public_key, client_address=f"10.77.0.{i}/32")
            for i in range(2, 255)]
    with pytest.raises(HTTPException) as caught:
        onboarding.idle_peer(device, gateway, rows)
    assert caught.value.status_code == 409


@pytest.mark.parametrize("tenant_count, organization_count, blocked", [
    (8, 7, None), (8, 8, "Organization"), (32, 1, "Production"),
])
async def test_production_onboarding_reserves_capacity_for_active_leases(tenant_count, organization_count, blocked):
    device, gateway = fixtures()
    idle = [SimpleNamespace(assigned_gateway_id=gateway.id, status="allocated",
                            lease_id=None, device_id=uuid.uuid4()) for _ in range(tenant_count)]
    leased = SimpleNamespace(assigned_gateway_id=gateway.id, status="allocated",
                             lease_id=uuid.uuid4(), device_id=uuid.uuid4())
    other = SimpleNamespace(assigned_gateway_id=uuid.uuid4(), status="allocated",
                            lease_id=None, device_id=uuid.uuid4())
    session = SimpleNamespace(scalar=AsyncMock(return_value=organization_count))
    args = (session, device, gateway.id, [*idle, leased, other])
    if blocked:
        with pytest.raises(HTTPException, match=blocked):
            await onboarding.require_production_onboarding_capacity(*args)
    else:
        await onboarding.require_production_onboarding_capacity(*args)
    if blocked == "Production":
        session.scalar.assert_not_awaited()
    else:
        session.scalar.assert_awaited_once()
        stmt, = session.scalar.await_args.args
        args = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}).params
        assert set(args.values()) == {device.tenant_id, device.host_org_id, *(row.device_id for row in idle)}


@pytest.mark.parametrize("failure", ["none", "green", "draining", "selling", "missing", "uncertified", "loaded", "production", "production-reuse", "busy", "hold", "retired", "program", "commit"])
async def test_endpoint_rechecks_authority_before_commit_and_never_updates_device(monkeypatch, failure):
    device, gateway = fixtures()
    production = failure in ("production", "production-reuse")
    if production:
        device.tenant_id = MARKETPLACE_TENANT_ID
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
        monkeypatch.setenv("HYPERMESH_PRIMARY_GATEWAY_ID", str(gateway.id))
        monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_ENDPOINT", "wireguard.example.com:51820")
        monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_OVERLAY", "10.78.0.0/24")
    existing = [onboarding.idle_peer(device, gateway, [])[0]] if failure in ("production-reuse", "draining", "selling", "uncertified", "loaded") else []
    if failure in ("draining", "selling", "missing", "loaded", "uncertified"):
        device.sell_state = "draining" if failure == "draining" else "selling"
    if failure == "loaded":
        device.loaded_catalog_id = "busy"
    if failure in ("green", "draining", "selling", "missing", "loaded"):
        device.path_b_state = "green"
    posture = device.sell_state, device.path_b_state
    body = OnboardingCheck(protocol_version=1, request_id=uuid.uuid4(),
                           device_id=device.id, nonce=secrets.token_hex(32))
    secret = "hm_dev_" + secrets.token_urlsafe(24)
    request = Request({"type":"http", "headers":[
        (b"authorization", ("Bearer "+secret).encode()),
        (b"x-tenant-id", str(device.tenant_id).encode())]})
    current = dict(class_available=True, class_id="agx-large", path_a_state="pending",
                   activation_allowed=False, selling_allowed=False, tunnel_verified=False)
    calls = []
    async def check(*args):
        calls.append("program")
        return {**current, "aiuditor_program_state":"unavailable" if failure=="program" else "ready"}
    async def auth(session, tenant, digest, received, *, lock=False):
        assert lock and tenant == device.tenant_id and received is body
        assert digest == hashlib.sha256(secret.encode()).hexdigest()
        calls.append("locked-authority")
        if failure == "retired":
            raise HTTPException(410, "retired")
        if failure == "hold":
            device.owner_close_requested_at = datetime.now(UTC)
        return device, current
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def execute(self, stmt, params):
            assert "pg_try_advisory_xact_lock" in str(stmt)
            assert tuple(params.values()) == onboarding.tunnel_lock_keys(device.tenant_id)
            calls.append("allocation-lock")
            return SimpleNamespace(scalar_one=lambda:failure != "busy")
        async def scalars(self, stmt):
            compiled = stmt.compile(dialect=postgresql.dialect())
            sql = str(compiled)
            assert "tenant_id =" in sql
            if production and "hypermesh_gateways" in sql:
                assert gateway.id in compiled.params.values()
            return SimpleNamespace(all=lambda:[gateway] if "hypermesh_gateways" in sql else existing)
        async def scalar(self, stmt):
            assert failure == "production"
            calls.append("onboarding-capacity")
            return 0
        def add(self, row):
            assert isinstance(row, onboarding.HypermeshTunnel)
            calls.append("peer")
        async def commit(self):
            calls.append("commit")
            if failure=="commit": raise SQLAlchemyError("private error")
        async def rollback(self): calls.append("rollback")
    async def guc(*args): pass
    monkeypatch.setattr(onboarding, "check_onboarding", check)
    monkeypatch.setattr(onboarding, "authenticated_snapshot", auth)
    monkeypatch.setattr(onboarding, "get_session_maker", lambda: Session)
    monkeypatch.setattr(onboarding, "set_current_tenant_id_guc", guc)
    if failure not in ("none", "green", "draining", "selling", "production", "production-reuse"):
        with pytest.raises(HTTPException) as caught:
            await onboarding.prepare_onboarding_tunnel(request,body,Response())
        assert caught.value.status_code == {"missing":409,"loaded":409,"uncertified":409,"busy":409,"hold":409,"retired":410,"program":409,"commit":503}[failure]
        assert "private error" not in str(caught.value.detail)
        if failure != "commit": assert "peer" not in calls and "commit" not in calls
    else:
        result = await onboarding.prepare_onboarding_tunnel(request,body,Response())
        writes = [] if existing else ["peer"]
        if failure == "production":
            writes.insert(0, "onboarding-capacity")
        assert calls == ["program","allocation-lock","locked-authority",*writes,"commit"]
        assert not result["activation_allowed"] and not result["selling_allowed"]
        assert not result["tunnel_verified"]
        assert result["tunnel"]["lease_id"] is None
        assert "private" not in repr(result)
        if production:
            assert result["tunnel"]["endpoint"] == "wireguard.example.com:51820"
            assert result["tunnel"]["client_address"] == "10.78.0.2/32"
            assert result["tunnel"]["probe_address"] == "10.78.0.1"
    assert (device.sell_state, device.path_b_state) == posture


def test_peer_rows_written_by_other_replica_are_reloaded():
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.domain.models import Tunnel, TunnelStatus
    persist = MemoryPersistSession()
    first, second = HypermeshStore(persist), HypermeshStore(persist)
    device, gateway = fixtures()
    row, _ = onboarding.idle_peer(device, gateway, [])
    peer = Tunnel(id=row.id,tenant_id=row.tenant_id,device_id=row.device_id,
        lease_id=None,status=TunnelStatus.ALLOCATED,endpoint=row.endpoint,
        server_private_key=row.server_private_key,server_public_key=row.server_public_key,
        peer_public_key=row.peer_public_key,allowed_ips=row.allowed_ips,
        client_address=row.client_address,assigned_gateway_id=row.assigned_gateway_id,
        created_at=datetime.now(UTC))
    assert not second.tunnels_for(device.tenant_id)
    first.tunnels_for(device.tenant_id)[peer.id] = peer
    assert second.tunnel_for_device(device.tenant_id,device.id).id == peer.id


def test_allocation_lock_is_shared_and_released_after_failure():
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.store import HypermeshStore
    persist = MemoryPersistSession()
    first, second = HypermeshStore(persist), HypermeshStore(persist)
    tenant = uuid.uuid4()
    with pytest.raises(RuntimeError):
        with first.tunnel_allocation_lock(tenant):
            with pytest.raises(ValueError, match="allocation busy"):
                with second.tunnel_allocation_lock(tenant):
                    pytest.fail("concurrent allocation entered")
            raise RuntimeError("allocation failed")
    with second.tunnel_allocation_lock(tenant):
        pass


def test_sql_allocation_lock_lifetime_and_contention():
    from hypermesh_service.persist import SqlPersistSession
    calls = []
    class Session:
        def __enter__(self): return self
        def __exit__(self, *args): calls.append("close")
        def execute(self, stmt, params):
            assert "pg_try_advisory_xact_lock" in str(stmt)
            calls.append("lock")
            return SimpleNamespace(scalar_one=lambda: available)
        def rollback(self): calls.append("release")
    persist = SqlPersistSession(Session)
    for available in (True, False):
        calls.clear()
        try:
            with persist.tunnel_allocation_lock(uuid.uuid4()):
                calls.append("body")
                raise RuntimeError("write failed")
        except (ValueError, RuntimeError):
            pass
        assert calls == (["lock", "body", "release", "close"] if available
                         else ["lock", "release", "close"])
