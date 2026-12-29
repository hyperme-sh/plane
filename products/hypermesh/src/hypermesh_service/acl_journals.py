"""ACL contact documents and the shared statement/delegation journal."""
from base64 import urlsafe_b64decode
from collections import Counter
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from hypermesh_service.acl_journal_store import (
    CONTACT, STATEMENT, Commit, Digest, Journal, JournalWrite, MIB, SquadJournalRead, encoded, parse, relation, require, scope, transaction, where,
)
from hypermesh_service.acl_media import router as media_router
from hypermesh_service.acl_vault import router as vault_router
from hypermesh_service.credential_source import Decision, Evaluation, Head

router = APIRouter(prefix="/hypermesh/internal/acl")
router.include_router(media_router)
router.include_router(vault_router)


class Contact(Evaluation):
    principal: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")
    kind: Literal["descriptor", "vault"]


class ContactCommit(Contact, Commit):
    pass


def contact(db, body):
    keys = {"principal": body.principal, "kind": body.kind}
    context = ["s3rch-contact-document-v1", body.tenant, body.source, body.principal, body.kind]
    low, high = (1, 8192) if body.kind == "descriptor" else (28, MIB)
    journal = Journal(db, body, CONTACT, keys, context, high, low)
    raw = journal.replacement()
    if raw and journal.held.raw is None:
        owners = select(CONTACT[0].c.principal).where(*where(CONTACT[0], scope(body))).union(
            select(CONTACT[1].c.principal).where(*where(CONTACT[1], scope(body))))
        principals = db.scalars(owners.limit(4097)).all()
        require(len(set(principals) | {body.principal}) <= 4096)
    return keys | journal.save(raw).response(not isinstance(body, Commit))


@router.post("/contacts/read")
def contact_read(request: Request, body: Contact):
    return transaction(request, body, contact)


@router.post("/contacts/commit")
def contact_commit(request: Request, body: ContactCommit):
    return transaction(request, body, contact)


class Floor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    minSeq: Head
    headSeq: Head
    headId: Digest


Owner = Annotated[str, Field(pattern=r"^[!-~]{1,512}$")]
Floors = Annotated[dict[Owner, Floor], Field(max_length=4096)]


class Statement(Decision):
    reader: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")
    readerDigest: Digest | None = None
    grantTarget: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")
    grantDigest: Digest | None = None
    scope: str = Field(pattern="^[A-Za-z0-9_-]{1,128}$")


class StatementCommit(Statement, Commit):
    expectedFloors: Floors
    floors: Floors = Field(default_factory=dict)


FLOOR_TABLES = [
    (relation(prefix + "forum_owner_chain_floor_scopes", "scope", "principal_limit"),
     relation(prefix + "forum_owner_chain_floors", "scope", "principal", "min_seq", "head_seq", "head_id"))
    for prefix in ("acl_", "acl_freshness_")
]


def read_floors(db, keys, limits, floors):
    limit = db.scalar(select(limits.c.principal_limit).where(*where(limits, keys)))
    if limit is None:
        return None, {}
    require(1 <= limit <= 4096)
    rows = db.execute(select(floors.c.principal, floors.c.min_seq, floors.c.head_seq, floors.c.head_id)
                      .where(*where(floors, keys)).limit(limit + 1))
    held = {owner: dict(minSeq=low, headSeq=seq, headId=anchor) for owner, low, seq, anchor in rows}
    require(len(held) <= limit)
    return limit, held


def owner_floors(db, body, owner_chain):
    keys = scope(body) | {"scope": body.scope}
    actual, protected = [read_floors(db, keys, *tables) for tables in FLOOR_TABLES]
    require(actual == protected)
    limit, held = actual
    require(not owner_chain or limit is not None)
    if isinstance(body, Commit):
        require(body.model_dump()["expectedFloors"] == held)
        require(not body.floors or (owner_chain and len(held.keys() | body.floors.keys()) <= limit))
        for principal, after in body.floors.items():
            before = held.get(principal)
            require(after.minSeq <= after.headSeq)
            if before:
                require(after.minSeq >= before["minSeq"] and after.headSeq >= before["headSeq"])
                require(after.headSeq != before["headSeq"] or after.headId == before["headId"])
            target = keys | {"principal": principal}
            for _, table in FLOOR_TABLES:
                write = table.update().where(*where(table, target)) if before else table.insert().values(**target)
                saved = db.execute(
                    write.values(min_seq=after.minSeq, head_seq=after.headSeq, head_id=after.headId)
                    .returning(table.c.min_seq, table.c.head_seq, table.c.head_id)
                ).one_or_none()
                require(saved == (after.minSeq, after.headSeq, after.headId))
            held[principal] = after.model_dump()
    return held


def additions(previous, proposed, field):
    old, new = previous.get(field, []), proposed.get(field, [])
    require(isinstance(old, list) and isinstance(new, list) and len(old) <= len(new) <= 1024)
    # Owner rotations are grouped ahead of statements. Compare the signed rows
    # by value while preserving every previously admitted cancellation.
    require(all(isinstance(row, dict) and isinstance(row.get("record"), dict) for row in new))
    held = Counter(map(encoded, old))
    current = Counter(map(encoded, new))
    require(held <= current and all(count == 1 for count in current.values()))
    return [row for row in new if encoded(row) not in held]


def fixed(doc):
    return {k: v for k, v in doc.items() if k not in ("rows", "delegationRows", "forumUpdates")}


def validate_append(body, previous, proposed):
    require(encoded(fixed(previous)) == encoded(fixed(proposed)))
    rows = additions(previous, proposed, "rows")
    delegations = additions(previous, proposed, "delegationRows")
    require(not (rows and delegations) and 1 <= len(rows + delegations) <= 65)
    require(len(encoded(rows + delegations)) <= 65536)
    old = previous.get("forumUpdates", {})
    new = proposed.get("forumUpdates", {})
    require(isinstance(old, dict) and isinstance(new, dict) and len(new) <= 256)
    require(all(key in new and encoded(new[key]) == encoded(value) for key, value in old.items()))
    added = new.keys() - old.keys()
    require(len(added) <= 1)
    for key in added:
        event = new[key]
        require(isinstance(event, dict) and event.get("tenant") == body.tenant
                and event.get("forumId") == previous.get("forum"))
        require(key == f"{event.get('deliveryId')}:{event.get('sequence')}")
        require(all(row.get("statementId") != event.get("statementId") for row in old.values()))
        require(any(row.get("kind") == "object" and row.get("record", {}).get("object") == event.get("statementId")
                    and row.get("record", {}).get("owner") == event.get("principal") for row in rows))


def statement(db, body):
    journal = Journal(db, body, STATEMENT, {"scope": body.scope}, [body.tenant, body.scope], 4 * MIB)
    require(journal.held.raw is not None)
    doc = parse(journal.held.raw)
    require(type(doc.get("policyUntil")) is int and body.evaluatedAt < doc["policyUntil"])
    body.limit_policy(doc["policyUntil"])
    floors = owner_floors(db, body, doc.get("rotationMode") == "owner-chain")
    raw = journal.replacement()
    if raw != journal.held.raw:
        validate_append(body, doc, parse(raw))
    return dict(scope=body.scope, floors=floors, **journal.save(raw).response(not isinstance(body, Commit)))


@router.post("/statements/delegation-read")
def delegation_read(request: Request, body: SquadJournalRead):
    return transaction(request, body, statement)


@router.post("/statements/read")
def statement_read(request: Request, body: Statement):
    return transaction(request, body, statement)


@router.post("/statements/commit")
def statement_commit(request: Request, body: StatementCommit):
    return transaction(request, body, statement)


SeaKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")]
Signature = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{128}$")]


class Rotation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    v: int = Field(ge=1, le=1)
    kind: Literal["owner-rotate"]
    principal: SeaKey
    seq: int = Field(ge=1, le=1)
    prevKey: SeaKey
    nextKey: SeaKey
    prevId: Digest
    issuedAt: Head
    prevSig: Signature
    nextSig: Signature

    def head_id(self):
        # SociACL ownerRotateBytes uses length-prefixed UTF-8, little endian.
        fields = ("sociacl-owner-rotate-v1", self.principal, "1", self.prevId,
                  self.prevKey, self.nextKey, str(self.issuedAt))
        return sha256(b"".join(len(s).to_bytes(4, "little") + s.encode("ascii") for s in fields)).hexdigest()


class Ownership(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    object: str = Field(pattern="^forum_p_[0-9a-f]{192}_[0-9a-f]{32}$")
    owner: SeaKey
    issuedAt: Head
    sig: Signature


class StatementInit(Statement, JournalWrite):
    rotation: Rotation
    ownership: Ownership
    policy: dict = Field(max_length=128)
    policyUntil: Head
    floor: Floor

    def initial_document(self):
        rotation, ownership = self.rotation, self.ownership
        owner = rotation.principal
        prefix = "forum_p_" + urlsafe_b64decode(owner.replace(".", "")).hex() + "_"
        require(ownership.owner == owner and ownership.object.startswith(prefix))
        require(rotation.prevId == "0" * 64 and rotation.prevKey == owner and rotation.nextKey != owner)
        require(rotation.issuedAt <= ownership.issuedAt <= self.evaluatedAt < self.policyUntil)
        require(self.floor.minSeq == self.floor.headSeq == 1 and self.floor.headId == rotation.head_id())
        rows = [
            dict(kind="owner-rotate", soul=self.floor.headId, record=rotation.model_dump()),
            dict(kind="object", soul=ownership.object, record=ownership.model_dump()),
        ]
        raw = encoded(dict(forum=ownership.object, rows=rows, rotationMode="owner-chain",
                           policy=self.policy, policyUntil=self.policyUntil))
        require(len(raw) <= 65536)
        return raw


def initialize_statement(db, body):
    owner = body.rotation.principal
    raw = body.initial_document()
    body.limit_policy(body.policyUntil)
    journal = Journal(db, body, STATEMENT, {"scope": body.scope}, [body.tenant, body.scope], 4 * MIB)
    keys = scope(body) | {"scope": body.scope}
    if journal.held.raw is None:
        journal.save(raw)
        for limits, floors in FLOOR_TABLES:
            db.execute(limits.insert().values(**keys, principal_limit=4096))
            db.execute(floors.insert().values(**keys, principal=owner, min_seq=1, head_seq=1,
                                              head_id=body.floor.headId))
    saved = journal.read()
    require(saved.revision == 0 and saved.raw == raw)
    held = owner_floors(db, body, True)
    require(held == {owner: body.floor.model_dump()})
    return dict(scope=body.scope, forum=body.ownership.object, floors=held, **saved.response(False))


@router.post("/statements/initialize")
def statement_initialize(request: Request, body: StatementInit):
    return transaction(request, body, initialize_statement, required_owner=body.rotation.principal)
