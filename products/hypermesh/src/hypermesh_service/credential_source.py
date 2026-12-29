"""Protected ACL history snapshots and conditional verified head observations."""
from base64 import b64encode
from hashlib import sha256
import os
from time import time
from typing import Annotated
from uuid import UUID, uuid5

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.private_data import SOURCE_ACCESS_ENV, database, result

router = APIRouter(prefix="/hypermesh/internal/acl/credential-source")
MAX_BYTES = 4 * 1024 * 1024
MAX_RECORD = 256 * 1024
MAX_ENTRIES = 16384
MAX_HEAD = 9007199254740991
FORK = b"acl-rotation-fork-v1\0"
UNAVAILABLE = "Credential source unavailable"
CONFLICT = "Credential source changed or incomplete"
Principal = Annotated[str, Field(min_length=1, max_length=512)]
Head = Annotated[int, Field(ge=0, le=MAX_HEAD)]


class Evaluation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    tenant: str = Field(min_length=36, max_length=36)
    source: str = Field(min_length=36, max_length=36)
    evaluatedAt: int = Field(ge=0, le=MAX_HEAD)


class Decision(Evaluation):
    """Only credential and forum calls may opt into bounded evaluation."""
    deadline: Head | None = None

    def limit_policy(self, until: int):
        if self.deadline is not None:
            self.deadline = min(self.deadline, until)


class Lookup(Decision):
    account: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class Observation(Lookup):
    authorityDigest: str = Field(pattern="^[a-f0-9]{64}$")
    heads: dict[Principal, Head] = Field(min_length=1, max_length=64)


class Confirmed(Evaluation):
    version: int
    authorityDigest: str


class Account(BaseModel):
    principal: Principal
    genesis: str
    entries: list[str]
    headFloor: Head | None


class Domain(Confirmed):
    accounts: list[Account]


def binding(name):
    value = os.getenv("PLANE_ACL_CREDENTIAL_" + name + "_ID", "")
    try:
        domain = UUID(value)
    except ValueError:
        raise HTTPException(503, UNAVAILABLE) from None
    if not domain.int or str(domain) != value:
        raise HTTPException(503, UNAVAILABLE)
    return value


def authorize(request, body, role=SOURCE_ACCESS_ENV):
    engine = database(request, role)
    if (body.tenant, body.source) != (binding("TENANT"), binding("SOURCE")):
        raise HTTPException(403, "Credential source not authorized")
    return engine


def current(body):
    if int(time()) != body.evaluatedAt:
        raise HTTPException(409, CONFLICT)


def check_decision(body):
    if not isinstance(body, Decision) or body.deadline is None:
        return current(body)
    if not body.evaluatedAt <= int(time()) < body.deadline <= body.evaluatedAt + 10:
        raise HTTPException(409, CONFLICT)


def partition(root, principal_hash):
    return str(uuid5(UUID(root), "sea-history-v1:" + principal_hash))


def principal_source(root, principal):
    return partition(root, sha256(principal.encode()).hexdigest())


def start_snapshot(db):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


def locked_checkpoint(db, scope, *, started=False):
    if not started:
        start_snapshot(db)
    db.execute(text("""
        SELECT set_config('statement_timeout','1000ms',true),
               set_config('lock_timeout','500ms',true),
               set_config('synchronous_commit','on',true),
               set_config('app.current_tenant_id',:tenant,true),
               set_config('app.acl_source_id',:source,true)
    """), scope)
    digest = db.scalar(text("""
        SELECT c.digest FROM acl_sources s
        JOIN acl_freshness_sources f USING (tenant_id,source_id)
        JOIN acl_authority_checkpoint c USING (tenant_id,source_id)
        JOIN tenants t ON t.id=s.tenant_id
        WHERE s.tenant_id=:tenant AND s.source_id=:source
          AND s.version=1 AND f.version=1 AND t.is_active
        FOR UPDATE OF s,f,c
    """), scope)
    if digest is None or len(digest) != 32:
        raise HTTPException(409, CONFLICT)
    return bytes(digest)


def check_capacity(db, scope):
    # Check sizes before the driver materializes the bytea columns.
    counts = db.execute(text("""
        SELECT count(*) FILTER (WHERE genesis), count(*) FILTER (WHERE NOT genesis),
               sum(size), max(size), max(owner_size)
        FROM (
            SELECT true AS genesis, octet_length(genesis) AS size, octet_length(principal) AS owner_size
            FROM acl_history_accounts WHERE tenant_id=:tenant AND source_id=:source
            UNION ALL
            SELECT false, octet_length(entry), octet_length(principal)
            FROM acl_history_entries WHERE tenant_id=:tenant AND source_id=:source
        ) sizes
    """), scope).one()
    accounts, entries, size, largest, owner = counts
    if not (1 <= accounts <= 64 and entries <= MAX_ENTRIES and size <= MAX_BYTES
            and largest <= MAX_RECORD and owner <= 512):
        raise HTTPException(409, CONFLICT)


def snapshot(db, scope):
    check_capacity(db, scope)
    accounts = {}
    for principal, genesis, floor in db.execute(text("""
        SELECT a.principal, a.genesis, h.head FROM acl_history_accounts a
        LEFT JOIN acl_history_head_floors h USING (tenant_id,source_id,principal)
        WHERE a.tenant_id=:tenant AND a.source_id=:source ORDER BY a.principal
    """), scope):
        if not principal or not genesis:
            raise HTTPException(409, CONFLICT)
        accounts[principal] = (bytes(genesis), [], floor)
    for principal, revision, row in db.execute(text("""
        SELECT principal, revision, entry FROM acl_history_entries
        WHERE tenant_id=:tenant AND source_id=:source ORDER BY principal,revision
    """), scope):
        entries = accounts[principal][1]
        entry = bytes(row)
        if not entry or revision != len(entries) + 1 or entry.startswith(FORK):
            raise HTTPException(409, CONFLICT)
        entries.append(entry)
    if any(floor is not None and floor > len(entries) for _, entries, floor in accounts.values()):
        raise HTTPException(409, CONFLICT)
    return accounts


def authority_digest(accounts):
    """ACL v1 checkpoint encoding, in database principal and revision order."""
    digest = sha256(b"acl-authority-snapshot-v1\0")

    def row(*fields):
        digest.update(b"R")
        for value in fields:
            if isinstance(value, bytes):
                tag, raw = b"B", value
            elif isinstance(value, str):
                tag, raw = b"S", value.encode()
            else:
                tag, raw = b"I", str(value).encode("ascii")
            digest.update(tag + len(raw).to_bytes(8, "big") + raw)

    digest.update(b"Thistory_accounts\0")
    for principal, (genesis, _, _) in accounts.items():
        row(principal, genesis)
    digest.update(b"Thistory_entries\0")
    for principal, (_, entries, _) in accounts.items():
        for revision, entry in enumerate(entries, 1):
            row(principal, revision, entry)
    digest.update(b"Thistory_head_floors\0")
    for principal, (_, _, floor) in accounts.items():
        if floor is not None:
            row(principal, floor)
    return digest.digest()


def observe_heads(db, scope, accounts, body, expected):
    if body.authorityDigest != expected.hex() or body.heads.keys() != accounts.keys():
        raise HTTPException(409, CONFLICT)
    changes = []
    for principal, (genesis, entries, floor) in accounts.items():
        head = body.heads[principal]
        if head < (floor or 0) or head > len(entries):
            raise HTTPException(409, CONFLICT)
        if head != floor:
            changes.append(dict(scope, principal=principal, head=head))
            accounts[principal] = (genesis, entries, head)
    if not changes:
        return expected
    db.execute(text("""
        INSERT INTO acl_history_head_floors(tenant_id,source_id,principal,head)
        VALUES (:tenant,:source,:principal,:head)
        ON CONFLICT (tenant_id,source_id,principal) DO UPDATE SET head=excluded.head
        WHERE acl_history_head_floors.head <= excluded.head
    """), changes)
    stored_floors = dict(db.execute(text("""
        SELECT principal, head FROM acl_history_head_floors WHERE tenant_id=:tenant AND source_id=:source
    """), scope).all())
    if stored_floors != body.heads:
        raise HTTPException(409, CONFLICT)
    updated = authority_digest(accounts)
    if db.execute(text("""
        UPDATE acl_authority_checkpoint SET digest=:updated
        WHERE tenant_id=:tenant AND source_id=:source AND digest=:expected
    """), dict(scope, updated=updated, expected=expected)).rowcount != 1:
        raise HTTPException(409, CONFLICT)
    return updated


def evaluate(request, body):
    engine = authorize(request, body)
    check_decision(body)
    scope = {"tenant": body.tenant, "source": body.source}
    payload = dict(scope, version=1, evaluatedAt=body.evaluatedAt)
    try:
        with engine.begin() as db:
            start_snapshot(db)
            principal = None
            if body.account is not None:
                db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), scope)
                principal = db.scalar(text("""
                    SELECT principal FROM auth_sea_enrollment
                    WHERE tenant_id=:tenant AND account=:account
                """), dict(scope, account=body.account))
                if not principal:
                    raise HTTPException(409, CONFLICT)
                scope["source"] = principal_source(body.source, principal)
            digest = locked_checkpoint(db, scope, started=True)
            accounts = snapshot(db, scope)
            if principal and set(accounts) != {principal}:
                raise HTTPException(409, CONFLICT)
            if authority_digest(accounts) != digest:
                raise HTTPException(409, CONFLICT)
            if isinstance(body, Observation):
                digest = observe_heads(db, scope, accounts, body, digest)
            else:
                payload["accounts"] = [
                    dict(principal=p, genesis=b64encode(genesis).decode("ascii"), headFloor=floor,
                         entries=[b64encode(entry).decode("ascii") for entry in entries])
                    for p, (genesis, entries, floor) in accounts.items()
                ]
            response = result(**payload, authorityDigest=digest.hex())
            check_decision(body)
    except SQLAlchemyError as exc:
        if getattr(getattr(exc, "orig", None), "sqlstate", None) in {"55P03", "40001", "40P01", "57014"}:
            raise HTTPException(409, CONFLICT) from None
        raise HTTPException(503, UNAVAILABLE) from None
    if not isinstance(body, Observation) or body.deadline is None:
        check_decision(body)
    return response


@router.post("/read", response_model=Domain)
def read(request: Request, body: Lookup):
    return evaluate(request, body)


@router.post("/observe", response_model=Confirmed)
def observe(request: Request, body: Observation):
    return evaluate(request, body)
