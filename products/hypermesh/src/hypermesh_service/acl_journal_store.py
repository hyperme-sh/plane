"""Storage primitives for ACL's signed document journals in migration 0059."""
from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import secrets
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import Uuid, column, func, select, table, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from hypermesh_service import credential_source as source
from hypermesh_service.private_data import JOURNAL_ACCESS_ENV, result

Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
MIB = 1024 * 1024


class AuthorityBound(source.Evaluation):
    authorityDigest: Digest


class JournalWrite(AuthorityBound):
    pass


class Commit(JournalWrite):
    expectedRevision: source.Head
    expectedCheckpoint: Digest | None
    heads: dict[source.Principal, source.Head] = Field(default_factory=dict, max_length=64)
    document: str | None = Field(default=None, min_length=1, max_length=8 * MIB)


def require(ok):
    if not ok:
        raise HTTPException(409, "Journal unavailable, changed or incomplete")


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def parse(raw):
    try:
        value = json.loads(raw.decode())
        require(type(value) is dict and encoded(value) == raw)
        return value
    except (ValueError, RecursionError):
        raise HTTPException(409, "Invalid journal document") from None


def decode(value, minimum, maximum):
    try:
        raw = b64decode(value, validate=True)
    except ValueError:
        raise HTTPException(422, "Invalid document encoding") from None
    if not minimum <= len(raw) <= maximum or b64encode(raw).decode() != value:
        raise HTTPException(422, "Invalid document encoding or size")
    return raw


def relation(name, *keys):
    return table(name, column("tenant_id", Uuid(as_uuid=False)), column("source_id", Uuid(as_uuid=False)),
                 *(column(key) for key in keys))


def ledger(name, checkpoint, *keys, payload="document"):
    return (relation(name, *keys, "revision", "nonce", payload), relation(checkpoint, *keys, "digest"))


CONTACT = ledger("acl_contact_documents", "acl_contact_checkpoints", "principal", "kind", payload="payload")
STATEMENT = ledger("acl_statement_scopes", "acl_statement_checkpoints", "scope")
MEDIA = ledger("acl_media_sources", "acl_media_checkpoints", "object")
GROUP = ledger("acl_group_media_sources", "acl_group_media_checkpoints", "predicate", "set_id")


def where(target, keys):
    return [target.c[key] == value for key, value in keys.items()]


def scope(body):
    return {"tenant_id": body.tenant, "source_id": body.source}


@dataclass(frozen=True)
class Document:
    revision: int = 0
    nonce: bytes | None = None
    raw: bytes | None = None
    checkpoint: bytes | None = None

    def response(self, reading):
        fields = dict(revision=self.revision, checkpoint=self.checkpoint.hex() if self.checkpoint else None)
        if reading:
            fields.update(nonce=b64encode(self.nonce).decode() if self.nonce else None,
                          document=b64encode(self.raw).decode() if self.raw else None)
        return fields


class Journal:
    def __init__(self, db, body, tables, keys, context, maximum, minimum=1):
        self.db, self.body = db, body
        self.data, self.anchor = tables
        self.keys = scope(body) | keys
        self.context = context
        self.minimum, self.maximum = minimum, maximum
        self.stable_nonce = tables is STATEMENT or tables is MEDIA
        self.payload = self.data.c.payload if tables is CONTACT else self.data.c.document
        self.held = self.read()
        if isinstance(body, Commit):
            require(self.held.response(False) == dict(revision=body.expectedRevision, checkpoint=body.expectedCheckpoint))

    def digest(self, revision, nonce, raw):
        if self.stable_nonce:
            inner = sha256(encoded(revision) + nonce + raw).digest()
            return sha256(encoded(self.context) + inner).digest()
        context = encoded([*self.context, revision])
        return sha256(len(context).to_bytes(8, "big") + context + nonce + raw).digest()

    def read(self):
        data, anchor = self.data, self.anchor
        row = self.db.execute(select(data.c.revision, func.substr(data.c.nonce, 1, 33),
                                     func.substr(self.payload, 1, self.maximum + 1))
                              .where(*where(data, self.keys))).one_or_none()
        checkpoint = self.db.scalar(select(func.substr(anchor.c.digest, 1, 33)).where(*where(anchor, self.keys)))
        if row is None:
            require(checkpoint is None)
            return Document()
        revision, nonce, raw = row
        require(0 <= revision <= source.MAX_HEAD and (self.stable_nonce or revision > 0))
        require(len(nonce) == 32 and self.minimum <= len(raw) <= self.maximum)
        digest = self.digest(revision, bytes(nonce), bytes(raw))
        require(digest == checkpoint)
        return Document(revision, bytes(nonce), bytes(raw), digest)

    def replacement(self):
        if isinstance(self.body, Commit) and self.body.document is not None:
            return decode(self.body.document, self.minimum, self.maximum)
        return self.held.raw

    def save(self, raw):
        old = self.held
        if old.raw == raw:
            return old
        require(old.revision < source.MAX_HEAD)
        revision = 0 if self.stable_nonce and old.raw is None else old.revision + 1
        nonce = old.nonce if old.nonce and self.stable_nonce else secrets.token_bytes(32)
        digest = self.digest(revision, nonce, raw)
        values = {"revision": revision, "nonce": nonce, self.payload.name: raw}
        if old.raw is None:
            self.db.execute(self.data.insert().values(**self.keys, **values))
            self.db.execute(self.anchor.insert().values(**self.keys, digest=digest))
        else:
            write = self.data.update().where(*where(self.data, self.keys), self.data.c.revision == old.revision)
            check = self.anchor.update().where(*where(self.anchor, self.keys), self.anchor.c.digest == old.checkpoint)
            require(self.db.execute(write.values(**values)).rowcount == 1)
            require(self.db.execute(check.values(digest=digest)).rowcount == 1)
        return Document(revision, nonce, raw, digest)


class SquadJournalRead(source.Decision):
    """Internal ACL verifier only. No acting user, proposed grants or updates."""
    scope: str = Field(pattern=r"^squad_[a-f0-9]{64}_[a-f0-9]{32}$")


def squad_partition(body):
    match = re.fullmatch(r"squad_([a-f0-9]{64})_[a-f0-9]{32}", body.scope)
    require(match and (isinstance(body, SquadJournalRead) or body.readerDigest is not None))
    return source.partition(body.source, match[1])


def participant(db, root, domain, principal):
    peer = dict(domain, source=source.principal_source(root, principal))
    expected = source.locked_checkpoint(db, peer, started=True)
    history = source.snapshot(db, peer)
    require(set(history) == {principal} and source.authority_digest(history) == expected)
    return history[principal]


def wire_account(principal, history):
    genesis, entries, floor = history
    return dict(principal=principal, genesis=b64encode(genesis).decode(), headFloor=floor,
                entries=[b64encode(entry).decode() for entry in entries])


def squad_accounts(db, request, stored, domain, accounts, owner):
    """Read only checkpointed signers of this journal and the authenticated caller."""
    require(len(accounts) == 1)
    creator = next(iter(accounts))
    require(source.principal_source(request.source, creator) == domain["source"])
    service_read = isinstance(request, SquadJournalRead)
    signers = {creator} if service_read else {creator, request.reader}
    if owner is not None:
        require(owner == creator == request.reader)
        require(request.ownership.object.endswith("_" + request.scope[-32:]))
    else:
        journal = Journal(db, stored, STATEMENT, {"scope": stored.scope},
                          [stored.tenant, stored.scope], 4 * MIB)
        require(journal.held.raw is not None)
        doc = parse(journal.held.raw)
        for row in doc["rows"] + doc.get("delegationRows", []):
            record = row["record"]
            signer = record.get("owner") or record.get("principal")
            require(isinstance(signer, str))
            signers.add(signer)
    # Retain the native verifier's per-graph work bound, independent of tenant size.
    require(len(signers) <= 64 and not getattr(request, "heads", None))
    for signer in sorted(signers - {creator}):
        accounts[signer] = participant(db, request.source, domain, signer)
    # A proposed contributor is not yet part of the fenced journal. Bind the
    # target separately so adding a grant does not invalidate its input fence.
    grant = {}
    target = None if service_read else request.grantTarget
    if target is not None:
        require(owner is None and request.reader == creator and target != creator)
        history = accounts.get(target) or participant(db, request.source, domain, target)
        proof = source.authority_digest({target: history}).hex()
        if isinstance(request, Commit):
            require(request.grantDigest == proof)
        else:
            grant = dict(grantAccount=wire_account(target, history), grantDigest=proof)
    db.execute(text("SELECT set_config('app.acl_source_id',:source,true)"), domain)
    if not service_read:
        actor = request.reader
        require(source.authority_digest({actor: accounts[actor]}).hex() == request.readerDigest)
    return dict(sorted(accounts.items())), grant


def transaction(request, body, operate, *, include_accounts=True, required_owner=None):
    engine = source.authorize(request, body, JOURNAL_ACCESS_ENV)
    source.check_decision(body)
    public = {"tenant": body.tenant, "source": body.source}
    scoped = isinstance(body, SquadJournalRead) or getattr(body, "reader", None) is not None
    domain = dict(public, source=squad_partition(body)) if scoped else public
    stored = body.model_copy(update={"source": domain["source"]}) if scoped else body
    try:
        with engine.begin() as db:
            digest = source.locked_checkpoint(db, domain)
            accounts = source.snapshot(db, domain)
            require(source.authority_digest(accounts) == digest)
            grant = {}
            if scoped:
                accounts, grant = squad_accounts(db, body, stored, domain, accounts, required_owner)
                digest = source.authority_digest(accounts)
            if isinstance(body, AuthorityBound):
                require(body.authorityDigest == digest.hex())
            if isinstance(body, JournalWrite):
                # Also serialize changes to distinct objects sharing one quota or
                # catalog. A waiting repeatable-read writer must restart its view.
                require(db.execute(text("""
                    UPDATE acl_sources SET version=1 WHERE tenant_id=:tenant AND source_id=:source
                """), domain).rowcount == 1)
                if isinstance(body, Commit) and body.heads:
                    digest = source.observe_heads(db, domain, accounts, body, digest)
            if required_owner is not None:
                require(required_owner in accounts)
            payload = operate(db, stored) | grant
            if include_accounts and not isinstance(body, JournalWrite):
                payload["accounts"] = [wire_account(p, history) for p, history in accounts.items()]
            response = result(**public, version=1, evaluatedAt=body.evaluatedAt,
                              authorityDigest=digest.hex(), **payload)
            source.check_decision(stored)
    except SQLAlchemyError as exc:
        if isinstance(exc, IntegrityError) or getattr(getattr(exc, "orig", None), "sqlstate", None) in {
            "55P03", "40001", "40P01", "57014"
        }:
            raise HTTPException(409, "Journal conflict") from None
        raise HTTPException(503, "Journal unavailable") from None
    if not isinstance(stored, JournalWrite) or getattr(stored, "deadline", None) is None:
        source.check_decision(stored)
    return response
