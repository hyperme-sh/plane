"""Run the pointer contract without requiring a live Plane database."""
from uuid import uuid4

from fastapi import HTTPException
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

from hypermesh_service.acl_vault import VaultCommit, VaultRead, pointer


@pytest.fixture
def store():
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("""CREATE TABLE acl_vault_pointers (
            tenant_id TEXT, source_id TEXT, principal TEXT, vault_id TEXT,
            object_id TEXT, revision TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(tenant_id, source_id, principal, vault_id, object_id))""")
        yield db
    engine.dispose()


@pytest.fixture
def selector():
    return dict(tenant=str(uuid4()), source=str(uuid4()), principal="A"*64 + "." + "B"*64,
                authorityDigest="1"*64, evaluatedAt=100, vaultId="2"*64, objectId=None)


def test_head_create_replace_replay_and_isolation(store, selector):
    read = VaultRead(**selector)
    assert pointer(store, read)["digest"] is None
    write = VaultCommit(**selector, expiresAt=160, expectedRevision=None, digest="3"*64)
    first = pointer(store, write)
    assert first == pointer(store, read)
    with pytest.raises(HTTPException):
        pointer(store, write)
    update = write.model_copy(update={"expectedRevision": first["revision"]})
    current = pointer(store, update)
    assert current["revision"] != first["revision"]
    with pytest.raises(HTTPException):
        pointer(store, update)
    assert pointer(store, read) == current
    for change in (dict(tenant=str(uuid4())), dict(source=str(uuid4())), dict(vaultId="a"*64),
                   dict(principal="B"*64 + "." + "A"*64), dict(objectId=write.digest)):
        assert pointer(store, VaultRead(**(selector | change)))["revision"] is None


def test_object_idempotency_and_refusals(store, selector):
    selector["objectId"] = "f"*64
    write = dict(selector, digest=selector["objectId"], expiresAt=101, expectedRevision=None)
    for change in (dict(digest="a"*64), dict(expiresAt=100), dict(expiresAt=161), dict(expectedRevision="b"*64)):
        with pytest.raises(HTTPException):
            pointer(store, VaultCommit(**(write | change)))
    assert pointer(store, VaultRead(**selector))["digest"] is None
    first = pointer(store, VaultCommit(**write))
    assert first == pointer(store, VaultCommit(**write))
    for change in (dict(objectId=""), dict(vaultId="F"*64), dict(principal="other"), dict(document="payload")):
        with pytest.raises(ValidationError):
            VaultCommit(**(write | change))
