import hashlib
import json

from fastapi import HTTPException
import pytest

from hypermesh_service.enrollment_history import records
from hypermesh_service.sea_enrollment import Proof


def test_attested_history_bound_to_enrollment(monkeypatch):
    issuer = "https://issuer.test"
    monkeypatch.setenv("KEYCLOAK_ISSUER", issuer)
    tenant = "afee9b29-1706-5590-bbbf-e58df8945ac0"
    account = json.dumps(["s3rch-sea-v1", tenant, issuer, "s3rch-web", "alice"], separators=(",", ":"))
    body = Proof(tenant=tenant, account=hashlib.sha256(account.encode()).hexdigest(), challenge="a"*43,
                 principal="a"*64+"."+"b"*64, history=dict(sub="alice", issuedAt=100, epub="a"*43+"."+"b"*43,
                 genesisSig="a"*128, linkSig="b"*128, genesisAttest="c"*256, linkAttest="d"*256))
    genesis, link = records(body)
    assert genesis["principal"] == link["principal"] == body.principal
    assert link["cred"] == dict(iss=issuer, tenant=tenant, sub="alice")
    body.history.sub = "mallory"
    with pytest.raises(HTTPException):
        records(body)


def test_fresh_owners_have_independent_history_partitions():
    from hypermesh_service.credential_source import partition, principal_source

    root = "afee9b29-1706-5590-bbbf-e58df8945ac0"
    owners = [f"{index:064d}." + "b" * 64 for index in range(65)]
    partitions = {principal_source(root, owner) for owner in owners}
    assert len(partitions) == len(owners)
    assert root not in partitions
    assert partitions == {partition(root, hashlib.sha256(owner.encode()).hexdigest()) for owner in owners}
