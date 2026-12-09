"""Peer storage contracts with an isolated database and no listener."""
import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "products/hypermesh/src"))

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from hypermesh_service.peer_inventory import Inventory, configured, grants, metadata, peers
from hypermesh_service.peer_handshake import VERSION


def declaration(tenant=None, key=None):
    identity = dict(repository="hyperme-sh/plane", version=VERSION,
                    protocol_version=1, environment="test")
    return dict(tenant_id=str(tenant or uuid4()), network="hyperme.sh", overlay="hypermesh",
                plane=identity, peers=[dict(plane=identity, public_key=key or base64.b64encode(b'x'*32).decode(),
                                          url="https://peer.invalid")])


@pytest.fixture
def inventory():
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    return Inventory(sessionmaker(engine)), engine


def test_seed_preserves_history_grants_and_absent_peers(inventory):
    owner, engine = inventory
    value = declaration()
    tenant, key = value['tenant_id'], value['peers'][0]['public_key']
    owner.seed(value)
    owner.seed(value)
    assert len(owner.list(tenant)) == 1
    assert not owner.allowed(tenant, key, 'peer.handshake')
    owner.grant(tenant, key, 'peer.handshake', datetime.now(UTC)+timedelta(minutes=1), 'owner')
    with engine.begin() as db:
        db.execute(update(peers).values(state='disabled', last_refusal='version'))
    value['peers'][0]['url'] = 'https://updated.invalid'
    owner.seed(value)
    row, = owner.list(tenant)
    assert row['url'] == 'https://updated.invalid'
    assert row['state'] == 'disabled' and row['last_refusal'] == 'version'
    assert not owner.allowed(tenant, key, 'peer.handshake')
    owner.seed(value | {'peers': []})
    assert len(owner.list(tenant)) == 1
    with engine.connect() as db:
        assert len(db.execute(select(grants)).all()) == 1


def test_tenant_isolation_expiry_and_no_implicit_grants(inventory):
    owner, _ = inventory
    value = declaration()
    tenant, key = value['tenant_id'], value['peers'][0]['public_key']
    other = str(uuid4())
    owner.seed(value)
    expiry = datetime.now(UTC)+timedelta(minutes=1)
    owner.grant(tenant, key, 'peer.handshake', expiry, 'owner')
    assert owner.allowed(tenant, key, 'peer.handshake')
    assert not owner.allowed(tenant, key, 'peer.handshake', now=expiry)
    assert not owner.allowed(other, key, 'peer.handshake')
    assert owner.list(other) == []
    with pytest.raises(ValueError, match='Unknown peer'):
        owner.grant(other, key, 'peer.handshake', expiry, 'owner')
    with pytest.raises(ValueError, match='Invalid peer grant'):
        owner.grant(tenant, key, 'unknown.capability', expiry, 'owner')


def test_invalid_seed_rolls_back_and_missing_configuration_is_off(inventory, monkeypatch, tmp_path):
    owner, _ = inventory
    value = declaration()
    value['peers'].append(value['peers'][0] | {'public_key': base64.b64encode(b'y'*32).decode(), 'url': 'http://bad.invalid'})
    with pytest.raises(ValueError):
        owner.seed(value)
    assert owner.list(value['tenant_id']) == []
    monkeypatch.delenv('HYPERMESH_PEER_PLANE_FILE', raising=False)
    assert configured(object()) is None
    monkeypatch.setenv('HYPERMESH_PEER_PLANE_FILE', str(tmp_path/'plane.json'))
    with pytest.raises(ValueError, match='owner database'):
        configured(object())


def test_migration_is_additive_and_forces_tenant_policy():
    root = Path(__file__).resolve().parents[1]
    ddl = (root/'products/hypermesh/src/hypermesh_service/migrations/0023.sql').read_text()
    assert 'DROP ' not in ddl and 'DELETE ' not in ddl
    assert ddl.count('FORCE ROW LEVEL SECURITY') == 2
    assert ddl.count('WITH CHECK') == 2
    assert 'INSERT INTO hypermesh_peer_grants' not in ddl


def test_schema_entrypoint_defines_all_helpers_before_main():
    import ast
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root/'products/hypermesh/src/hypermesh_service/schema_startup.py').read_text())
    guard = next(node for node in tree.body if isinstance(node, ast.If)
                 and "__name__" in ast.unparse(node.test))
    helpers = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    assert all(node.lineno < guard.lineno for node in helpers)
