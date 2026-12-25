"""Atomic ACL media/group metadata. Payload delivery stays in Storage."""
from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text

from hypermesh_service.acl_journal_store import (
    GROUP, MEDIA, Commit, Digest, Journal, MIB, encoded, parse, relation, require, scope, transaction, where,
)
from hypermesh_service.credential_source import Evaluation

router = APIRouter()
ACTIVE = relation("acl_media_active", "object")
OBJECT_ALLOCATION = [relation(prefix + "media_allocations", "object", "allocation", "digest")
                     for prefix in ("acl_", "acl_freshness_")]
GROUP_ALLOCATION = [relation(prefix + "group_allocations", "predicate", "set_id", "allocation", "digest")
                    for prefix in ("acl_", "acl_freshness_")]


class Grant(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str
    digest: Digest

    @field_validator("id")
    @classmethod
    def canonical_uuid(cls, value):
        parsed = UUID(value)
        if not parsed.int or str(parsed) != value:
            raise ValueError("Canonical allocation ID required")
        return value


class Media(Evaluation):
    object: str = Field(pattern="^media_[!-~]{1,506}$")


class Group(Evaluation):
    predicate: Literal["same-group", "named-circle"]
    setId: str = Field(pattern="^set_[!-~]{1,508}$")


class AllocationCommit(Commit):
    expectedCatalog: Digest
    expectedAllocation: Grant | None
    allocation: Grant | None = None


class MediaCommit(Media, AllocationCommit):
    pass


class GroupCommit(Group, AllocationCommit):
    pass


def catalog(db, body):
    # Cover both collections so withdrawal on a group invalidates an object
    # decision even if the object's own document hasn't changed.
    domain = {"tenant": body.tenant, "source": body.source}
    objects = db.execute(text("""
        SELECT a.object, c.digest, s.revision FROM acl_media_active a
        LEFT JOIN acl_media_checkpoints c USING (tenant_id, source_id, object)
        LEFT JOIN acl_media_sources s USING (tenant_id, source_id, object)
        WHERE a.tenant_id=:tenant AND a.source_id=:source ORDER BY a.object LIMIT 65
    """), domain).all()
    groups = db.execute(text("""
        SELECT predicate, set_id, c.digest, s.revision FROM acl_group_media_sources s
        FULL JOIN acl_group_media_checkpoints c USING (tenant_id, source_id, predicate, set_id)
        WHERE tenant_id=:tenant AND source_id=:source ORDER BY predicate,set_id LIMIT 65
    """), domain).all()
    require(len(objects) <= 64 and len(groups) <= 64)
    require(all(row[-1] is not None and row[-2] and len(row[-2]) == 32 for row in objects + groups))
    records = [[*row[:-2], bytes(row[-2]).hex(), row[-1]] for row in objects + groups]
    return dict(objects=[row[0] for row in objects],
                groups=[dict(predicate=row[0], setId=row[1]) for row in groups],
                catalogDigest=sha256(encoded([domain, records])).hexdigest())


def allocation(db, body, keys, tables):
    bound = scope(body) | keys
    rows = [db.execute(select(t.c.allocation, t.c.digest).where(*where(t, bound))).one_or_none()
            for t in tables]
    require(rows[0] == rows[1])
    if rows[0] is None:
        return None
    identifier, digest = rows[0]
    require(len(digest) == 32)
    return {"id": identifier, "digest": bytes(digest).hex()}


def consume(db, body, keys, tables, held):
    if not body.allocation:
        return held
    wanted = body.allocation.model_dump()
    if held:
        require(wanted == held)
        return held
    require(body.document is not None)
    values = scope(body) | keys | {"allocation": wanted["id"], "digest": bytes.fromhex(wanted["digest"])}
    # Unique allocation and resource constraints on both independent tables.
    for target in tables:
        db.execute(target.insert().values(**values))
    return wanted


def policy(document, body):
    require(type(document.get("policyUntil")) is int and body.evaluatedAt < document["policyUntil"])
    require(isinstance(document.get("policy"), dict))


def group_binding(body, document, grant):
    policy(document, body)
    bound = document.get("allocation")
    if grant is None:
        require(bound is None)
        return
    require(isinstance(bound, dict) and bound.get("allocation") == grant["id"])
    claims = bound.get("claims")
    require(isinstance(claims, dict) and claims.get("tenant") == body.tenant and claims.get("source") == body.source
            and claims.get("predicate") == body.predicate and claims.get("set") == body.setId)
    require(sha256(encoded(bound)).hexdigest() == grant["digest"])


def group(db, body, index):
    keys = dict(predicate=body.predicate, set_id=body.setId)
    context = ["group-media-v1", body.tenant, body.predicate, body.setId]
    journal = Journal(db, body, GROUP, keys, context, 4 * MIB)
    grant = allocation(db, body, keys, GROUP_ALLOCATION)
    before = parse(journal.held.raw) if journal.held.raw else None
    if before is not None:
        group_binding(body, before, grant)
    else:
        require(grant is None)
    raw = journal.replacement()
    if isinstance(body, Commit):
        check_expected(body, index, grant)
        grant = consume(db, body, keys, GROUP_ALLOCATION, grant)
        if raw is not None:
            updated = parse(raw)
            group_binding(body, updated, grant)
            if before is None:
                require(len(index["groups"]) < 64)
            else:
                require(updated["policyUntil"] == before["policyUntil"]
                        and encoded(updated["policy"]) == encoded(before["policy"]))
    saved = journal.save(raw)
    return dict(predicate=body.predicate, setId=body.setId, allocation=grant,
                **saved.response(not isinstance(body, Commit)))


def check_expected(body, index, grant):
    expected = body.expectedAllocation.model_dump() if body.expectedAllocation else None
    require(expected == grant and body.expectedCatalog == index["catalogDigest"])


def validate_media(body, document):
    if "deletion" not in document:
        policy(document, body)
        return True
    deleted = document["deletion"]
    require(isinstance(deleted, dict) and {"owner", "command", "proofDigest", "claims"} <= deleted.keys())
    return deleted.get("cleanupComplete") is not True


def update_media(db, body, keys, index, grant, before, updated):
    active = body.object in index["objects"]
    if before is None:
        require(not active and len(index["objects"]) < 64 and body.allocation is not None)
        require("deletion" not in updated)
        db.execute(ACTIVE.insert().values(**scope(body), **keys))
    else:
        require(active and body.allocation is None)
        if "deletion" in before:
            require(encoded(updated) == encoded(before | {"deletion": before["deletion"] | {"cleanupComplete": True}}))
            require(grant is not None)
            require(db.execute(ACTIVE.delete().where(*where(ACTIVE, scope(body) | keys))).rowcount == 1)
        else:
            require(encoded(updated.get("policy")) == encoded(before["policy"]))
            require(updated.get("policyUntil") == (0 if "deletion" in updated else before["policyUntil"]))
            require(validate_media(body, updated))
    return consume(db, body, keys, OBJECT_ALLOCATION, grant)


def media(db, body, index):
    keys = {"object": body.object}
    context = ["private-media-v1", body.tenant, body.object]
    journal = Journal(db, body, MEDIA, keys, context, 6 * MIB)
    grant = allocation(db, body, keys, OBJECT_ALLOCATION)
    active = body.object in index["objects"]
    before = parse(journal.held.raw) if journal.held.raw else None
    if before is not None:
        require(active == validate_media(body, before))
    else:
        require(not active and grant is None)
    raw = journal.replacement()
    if isinstance(body, Commit):
        check_expected(body, index, grant)
        if raw != journal.held.raw:
            updated = parse(raw)
            active = validate_media(body, updated)
            saved = journal.save(raw)
            grant = update_media(db, body, keys, index, grant, before, updated)
            return dict(object=body.object, active=active, allocation=grant, **saved.response(False))
        require(body.allocation is None)
    return dict(object=body.object, active=active, allocation=grant,
                **journal.held.response(not isinstance(body, Commit)))


def resource(db, body):
    index = catalog(db, body)
    data = group(db, body, index) if isinstance(body, Group) else media(db, body, index)
    if isinstance(body, Commit) and body.document is not None:
        index = catalog(db, body)
    return data | {"catalogDigest": index["catalogDigest"]}


@router.post("/media/catalog")
def media_catalog(request: Request, body: Evaluation):
    return transaction(request, body, catalog, include_accounts=False)


@router.post("/media/read")
def media_read(request: Request, body: Media):
    return transaction(request, body, resource)


@router.post("/media/commit")
def media_commit(request: Request, body: MediaCommit):
    return transaction(request, body, resource)


@router.post("/groups/read")
def group_read(request: Request, body: Group):
    return transaction(request, body, resource)


@router.post("/groups/commit")
def group_commit(request: Request, body: GroupCommit):
    return transaction(request, body, resource)
