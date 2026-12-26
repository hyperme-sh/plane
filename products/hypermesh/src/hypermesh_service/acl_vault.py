"""Publish references to immutable Storage candidates under the ACL source lock."""
import secrets
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import Field
from sqlalchemy import select

from hypermesh_service.acl_journal_store import (
    AuthorityBound, Digest, JournalWrite, relation, require, scope, transaction, where,
)
from hypermesh_service.credential_source import MAX_HEAD

router = APIRouter(prefix="/vault")
POINTERS = relation("acl_vault_pointers", "principal", "vault_id", "object_id", "revision", "digest")


class VaultRead(AuthorityBound):
    principal: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")]
    vaultId: Digest
    objectId: Digest | None


class VaultCommit(VaultRead, JournalWrite):
    expectedRevision: Digest | None
    digest: Digest
    expiresAt: int = Field(ge=1, le=MAX_HEAD)


def publish(db, body, keys, held):
    # transaction() checks evaluatedAt against the clock again before commit.
    require(body.evaluatedAt < body.expiresAt <= body.evaluatedAt + 60)
    if body.objectId is not None:
        require(body.expectedRevision is None and body.objectId == body.digest)
        if held is not None:
            return held
    require(body.expectedRevision == (held.revision if held else None))
    values = dict(revision=secrets.token_hex(32), digest=body.digest)
    if held is None:
        db.execute(POINTERS.insert().values(**keys, **values))
    else:
        update = POINTERS.update().where(*where(POINTERS, keys), POINTERS.c.revision == held.revision)
        require(db.execute(update.values(**values)).rowcount == 1)
    return values


def pointer(db, body):
    keys = scope(body) | dict(principal=body.principal, vault_id=body.vaultId, object_id=body.objectId or "")
    query = select(POINTERS.c.revision, POINTERS.c.digest).where(*where(POINTERS, keys))
    held = db.execute(query).mappings().one_or_none()
    if held is not None:
        require(body.objectId is None or held.digest == body.objectId)
    if isinstance(body, VaultCommit):
        held = publish(db, body, keys, held)
    return dict(principal=body.principal, vaultId=body.vaultId, objectId=body.objectId,
                **(held or dict(revision=None, digest=None)))


@router.post("/read")
def read(request: Request, body: VaultRead):
    return transaction(request, body, pointer, include_accounts=False, required_owner=body.principal)


@router.post("/commit")
def commit(request: Request, body: VaultCommit):
    return transaction(request, body, pointer, include_accounts=False, required_owner=body.principal)
