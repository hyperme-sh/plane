"""Persist Auth-attested initial history in the enrollment transaction."""
from hashlib import sha256
import json
import os

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service.credential_source import authority_digest, binding, principal_source, snapshot


class Attested(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    issuedAt: int = Field(ge=1, le=9007199254740)
    epub: str = Field(pattern=r"^[A-Za-z0-9_-]{43}[.][A-Za-z0-9_-]{43}$")
    sub: str = Field(min_length=1, max_length=255)
    genesisSig: str = Field(pattern=r"^[A-Za-z0-9_-]{128}$")
    linkSig: str = Field(pattern=r"^[A-Za-z0-9_-]{128}$")
    genesisAttest: str = Field(min_length=128, max_length=4096)
    linkAttest: str = Field(min_length=128, max_length=4096)


def require(condition):
    if not condition:
        raise HTTPException(409, "Enrollment history conflict")


def records(body):
    proof = body.history
    tenant = str(body.tenant)
    issuer = os.environ["KEYCLOAK_ISSUER"]
    account = json.dumps(["s3rch-sea-v1", tenant, issuer, "s3rch-web", proof.sub], separators=(",", ":"))
    require(sha256(account.encode()).hexdigest() == body.account)
    common = dict(v=1, principal=body.principal, issuedAt=proof.issuedAt)
    genesis = dict(common, kind="genesis-epub", epub=proof.epub, keySig=proof.genesisSig, attest=proof.genesisAttest)
    link = dict(common, kind="oidc", cred=dict(iss=issuer, tenant=tenant, sub=proof.sub),
                nonce=sha256(body.challenge.encode()).hexdigest(), keySig=proof.linkSig, attest=proof.linkAttest)
    return genesis, link


def enroll(db, body):
    genesis, link = records(body)
    require(str(body.tenant) == binding("TENANT"))
    scope = dict(tenant=str(body.tenant), source=principal_source(binding("SOURCE"), body.principal))
    db.execute(text("SELECT set_config('app.acl_source_id',:source,true)"), scope)
    # Serialize the first insert, then follow the same source lock order as observations.
    created = db.scalar(text("""
        INSERT INTO acl_sources(tenant_id,source_id,version)
        SELECT id,:source,1 FROM tenants WHERE id=:tenant AND is_active
        ON CONFLICT DO NOTHING RETURNING version
    """), scope)
    if created:
        db.execute(text("INSERT INTO acl_freshness_sources(tenant_id,source_id,version) VALUES (:tenant,:source,1)"), scope)
        db.execute(text("""INSERT INTO acl_authority_checkpoint(tenant_id,source_id,digest)
                        VALUES (:tenant,:source,:digest)"""), dict(scope, digest=authority_digest({})))
    digest = db.scalar(text("""
        SELECT c.digest FROM acl_sources s JOIN acl_freshness_sources f USING (tenant_id,source_id)
        JOIN acl_authority_checkpoint c USING (tenant_id,source_id) JOIN tenants t ON t.id=s.tenant_id
        WHERE s.tenant_id=:tenant AND s.source_id=:source AND t.is_active AND s.version=1 AND f.version=1
        FOR UPDATE OF s,f,c
    """), scope)
    accounts = {} if created else snapshot(db, scope)
    require(digest == authority_digest(accounts))
    if not created:
        require(set(accounts) == {body.principal})
        stored, entries, _ = accounts[body.principal]
        require(json.loads(stored)["epub"] == genesis["epub"] and entries
                and json.loads(entries[0])["cred"] == link["cred"])
        return
    params = dict(scope, principal=body.principal, genesis=json.dumps(genesis).encode(), entry=json.dumps(link).encode())
    db.execute(text("""INSERT INTO acl_history_accounts(tenant_id,source_id,principal,genesis)
                    VALUES (:tenant,:source,:principal,:genesis)"""), params)
    db.execute(text("""INSERT INTO acl_history_entries(tenant_id,source_id,principal,revision,entry)
                    VALUES (:tenant,:source,:principal,1,:entry)"""), params)
    updated = authority_digest(snapshot(db, scope))
    require(db.execute(text("""UPDATE acl_authority_checkpoint SET digest=:updated
        WHERE tenant_id=:tenant AND source_id=:source AND digest=:digest"""),
        dict(scope, updated=updated, digest=digest)).rowcount == 1)
