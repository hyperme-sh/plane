"""Tenant-locked Storage metadata. Provider bytes never enter Plane."""
from base64 import urlsafe_b64decode
from contextlib import contextmanager
import os
from hypermesh_service.credential_guard import MEDIA, admit_media, check_media_configuration
from time import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, column, delete, func, insert, literal, or_, select, table, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from hypermesh_service.private_data import database

router = APIRouter(prefix="/hypermesh/internal/storage/recovery")
ACCESS_ENV = MEDIA
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
MAX_BYTES = 64 * 1024 * 1024
UNAVAILABLE = "Storage registry unavailable"


def conflict():
    raise HTTPException(409, "Object state conflicts with this operation")


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class BrowserReservation(Contract):
    tenant: str
    owner: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")
    slot: Digest
    length: int = Field(ge=1, le=MAX_BYTES)

    @model_validator(mode="after")
    def canonical(self):
        if str(UUID(self.tenant)) != self.tenant or not UUID(self.tenant).int:
            raise ValueError("Invalid scope")
        return self


class Scope(Contract):
    tenant: str
    issuer: str
    source: str
    object: str = Field(pattern="^(media|set)_p_[a-f0-9]{192}_[a-f0-9]{32}$")
    owner: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")

    @property
    def group(self):
        return self.object.startswith("set_")

    @model_validator(mode="after")
    def canonical(self):
        for value in (self.tenant, self.issuer, self.source):
            if str(UUID(value)) != value or not UUID(value).int:
                raise ValueError("Invalid scope")
        if self.object.split("_")[2] != urlsafe_b64decode(self.owner.replace(".", "")).hex():
            raise ValueError("Wrong object owner")
        return self


class Allocation(Scope):
    allocation: str
    policyDigest: Digest
    bindingDigest: Digest
    predicate: Literal["same-group", "named-circle"] | None = None
    issuedAt: int = Field(ge=0)
    expiresAt: int = Field(le=2**53 - 1)

    @model_validator(mode="after")
    def valid(self):
        if (str(UUID(self.allocation)) != self.allocation or not UUID(self.allocation).int
                or not 0 < self.expiresAt - self.issuedAt <= 300 or self.group != (self.predicate is not None)):
            raise ValueError("Invalid allocation")
        return self


class Located(Scope):
    location: Digest


class Reference(Located):
    kind: Literal["ciphertext", "wrap"]
    digest: Digest
    length: int = Field(ge=1, le=MAX_BYTES)

    @model_validator(mode="after")
    def valid(self):
        if self.kind == "ciphertext" and (self.group or self.length < 33):
            raise ValueError("Invalid ciphertext")
        if self.kind == "wrap" and self.length > 65536:
            raise ValueError("Invalid wrap")
        return self


class Retirement(Located):
    command: Digest


class Payload(Contract):
    kind: Literal["ciphertext", "wrap"]
    digest: Digest
    length: int


class Snapshot(Scope):
    allocation: str
    policyDigest: Digest
    bindingDigest: Digest
    predicate: str | None
    issuedAt: int
    expiresAt: int
    phase: int
    command: str | None
    providerLocation: str | None
    references: list[Payload]
    quota: dict[str, int]
    ownerActive: int


def relation(name, fields):
    return table(name, *(column(key) for key in fields.split()))


retired = relation("storage_retired_payloads", "tenant_id family provider_location kind digest")


class Registry:
    def __init__(self, db, body):
        self.db, self.body = db, body
        self.family = "group" if body.group else "media"
        self.key = "set_id" if body.group else "object_id"
        self.binding = "creation_digest" if body.group else "ownership_digest"
        prefix = "storage_" + self.family
        self.objects = relation(prefix + "_objects", f"tenant_id {self.key} owner_principal source_id "
            f"issuer_id allocation_id policy_digest {self.binding} issued_at expires_at phase deletion_command updated_at"
            + (" predicate" if body.group else ""))
        self.locations = relation(prefix + "_locations", f"tenant_id {self.key} provider_location")
        self.refs = relation(prefix + "_refs", f"tenant_id {self.key} digest byte_length" + ("" if body.group else " kind"))
        self.ids = {"tenant_id": UUID(body.tenant), self.key: body.object}

    def target(self, rel):
        return and_(*(rel.c[k] == v for k, v in self.ids.items()))

    def held(self):
        row = self.db.execute(select(self.objects).where(self.target(self.objects)).with_for_update()).mappings().one_or_none()
        if row and (row.owner_principal, str(row.issuer_id), str(row.source_id)) != (
                self.body.owner, self.body.issuer, self.body.source):
            conflict()
        return row

    def active_count(self, owner=False):
        obj = self.objects.c
        query = select(func.count()).select_from(self.objects).where(obj.tenant_id == self.ids["tenant_id"], obj.phase != 2)
        if owner:
            query = query.where(obj.owner_principal == self.body.owner, obj.issuer_id == UUID(self.body.issuer))
        return self.db.scalar(query)

    def quota(self):
        o, r = self.objects.c, self.refs.c
        own = o.owner_principal == self.body.owner
        joined = self.refs.join(self.objects, and_(r.tenant_id == o.tenant_id, r[self.key] == o[self.key]))
        query = select(func.count().filter(own), func.sum(r.byte_length).filter(own),
                       func.sum(r.byte_length)).select_from(joined).where(r.tenant_id == self.ids["tenant_id"])
        if not self.body.group:
            query = query.where(r.kind == "ciphertext")
        count, owned, total = self.db.execute(query).one()
        return dict(ownerObjects=count, ownerBytes=int(owned or 0), tenantBytes=int(total or 0))

    def snapshot(self):
        row = self.held()
        if row is None:
            raise HTTPException(404, "Missing allocation")
        loc = self.db.scalar(select(self.locations.c.provider_location).where(self.target(self.locations)))
        if loc and isinstance(self.body, Located) and self.body.location != loc:
            conflict()
        r = self.refs.c
        kind = literal("wrap") if self.body.group else r.kind
        refs = [Payload(kind=k, digest=d, length=n) for k, d, n in self.db.execute(
            select(kind, r.digest, r.byte_length).where(self.target(self.refs)).order_by(kind, r.digest))]
        if refs and (loc is None or row.phase == 2):
            conflict()
        return Snapshot(**self.body.model_dump(include=set(Scope.model_fields)),
            allocation=str(row.allocation_id), policyDigest=row.policy_digest, bindingDigest=row[self.binding],
            predicate=row.get("predicate"), issuedAt=row.issued_at, expiresAt=row.expires_at,
            phase=row.phase, command=row.deletion_command, providerLocation=loc,
            references=refs, quota=self.quota(), ownerActive=self.active_count(True))

    def allocate(self):
        body = self.body
        if not body.issuedAt <= int(time()) < body.expiresAt:
            conflict()
        row = self.held()
        if row:
            if row.phase or (row.policy_digest, row[self.binding], row.get("predicate")) != (
                    body.policyDigest, body.bindingDigest, body.predicate):
                conflict()
            return
        if self.active_count() >= 64:
            raise HTTPException(403, "Allocation quota exceeded")
        values = {**self.ids, self.binding: body.bindingDigest, "owner_principal": body.owner,
                  "issuer_id": UUID(body.issuer), "source_id": UUID(body.source), "allocation_id": UUID(body.allocation),
                  "policy_digest": body.policyDigest, "issued_at": body.issuedAt, "expires_at": body.expiresAt}
        if body.group:
            values["predicate"] = body.predicate
        self.db.execute(insert(self.objects).values(**values))

    def marker(self, payload):
        return dict(tenant_id=self.ids["tenant_id"], family=self.family,
                    provider_location=self.body.location, kind=payload.kind, digest=payload.digest)

    def reference(self):
        body, state = self.body, self.snapshot()
        if state.phase:
            conflict()
        marker = self.marker(body)
        if self.db.scalar(select(retired.c.digest).where(*(retired.c[k] == v for k, v in marker.items()))):
            conflict()
        for ref in state.references:
            if (ref.kind, ref.digest) == (body.kind, body.digest):
                if ref.length != body.length:
                    conflict()
                return
        if body.kind == "ciphertext":
            if any(ref.kind == body.kind for ref in state.references):
                conflict()
            quota = state.quota
            if (quota["ownerObjects"] >= 8 or quota["ownerBytes"] + body.length > MAX_BYTES
                    or quota["tenantBytes"] + body.length > 4 * MAX_BYTES):
                raise HTTPException(403, "Media quota exceeded")
        elif sum(r.kind == "wrap" for r in state.references) >= (4096 if body.group else 128):
            raise HTTPException(403, "Wrap quota exceeded")
        if state.providerLocation is None:
            self.db.execute(insert(self.locations).values(**self.ids, provider_location=body.location))
        values = dict(self.ids, digest=body.digest, byte_length=body.length)
        if not body.group:
            values["kind"] = body.kind
        self.db.execute(insert(self.refs).values(**values))

    def retire(self):
        body, state = self.body, self.snapshot()
        if state.phase:
            if state.command != body.command:
                conflict()
            return
        self.db.execute(update(self.objects).where(self.target(self.objects)).values(
            phase=1, deletion_command=body.command, updated_at=func.now()))
        # Storage group_key includes the set ID. Equal digests in different
        # sets occupy different provider keys. The permanent set phase fences
        # every wrap in this set, so keep all its references until finish.
        if body.group:
            return
        # Drop shared media references immediately. Only the last holder ever returns
        # a deletion instruction. These references remain charged until finish.
        r, l = self.refs.c, self.locations.c
        joined = self.refs.outerjoin(self.locations, and_(r.tenant_id == l.tenant_id, r[self.key] == l[self.key]))
        others = select(r.digest).select_from(joined).where(r.tenant_id == self.ids["tenant_id"],
            r[self.key] != body.object, or_(l.provider_location == body.location, l.provider_location.is_(None)))
        own = self.target(self.refs)
        # Include the kind in the comparison, even for equal payload digests.
        for kind in ("ciphertext", "wrap"):
            shared = others.where(r.kind == kind)
            owned = and_(own, r.kind == kind)
            self.db.execute(delete(self.refs).where(owned, r.digest.in_(shared.correlate(None))))
        markers = [self.marker(ref) for ref in self.snapshot().references]
        if markers:
            self.db.execute(insert(retired), markers)

    def finish(self):
        state = self.snapshot()
        if not state.phase or state.command != self.body.command:
            conflict()
        if state.phase == 1:
            self.db.execute(delete(self.refs).where(self.target(self.refs)))
            self.db.execute(update(self.objects).where(self.target(self.objects)).values(phase=2, updated_at=func.now()))


def authorize(request, body):
    from controlplane_api.config import settings

    admit_media(request)
    check_media_configuration(settings)
    engine = database(request, ACCESS_ENV)
    names = ("tenant",) if isinstance(body, BrowserReservation) else ("tenant", "issuer", "source")
    for name in names:
        expected = os.getenv("PLANE_STORAGE_MEDIA_" + name.upper() + "_ID")
        if not expected:
            raise HTTPException(503, UNAVAILABLE)
        if expected != getattr(body, name):
            raise HTTPException(403, "Storage domain refused")
    return engine


@contextmanager
def locked_connection(request, body):
    try:
        with authorize(request, body).begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            db.execute(text("""SELECT set_config('app.current_tenant_id',:tenant,true),
                set_config('lock_timeout','2s',true), set_config('statement_timeout','5s',true),
                set_config('synchronous_commit','on',true)"""), {"tenant": body.tenant})
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"),
                             {"tenant": UUID(body.tenant)}):
                raise HTTPException(403, "Storage tenant unavailable")
            yield db
    except IntegrityError:
        conflict()
    except SQLAlchemyError:
        raise HTTPException(503, UNAVAILABLE) from None


@contextmanager
def transaction(request, body):
    with locked_connection(request, body) as db:
        yield Registry(db, body)


@router.post("/reserve")
def reserve(request: Request, body: BrowserReservation) -> BrowserReservation:
    slots = relation("storage_browser_reservations", "tenant_id owner_principal slot byte_length")
    values = dict(tenant_id=UUID(body.tenant), owner_principal=body.owner, slot=body.slot)
    c = slots.c
    tenant = c.tenant_id == values["tenant_id"]
    own = c.owner_principal == body.owner
    entry = and_(tenant, own, c.slot == body.slot)
    with locked_connection(request, body) as db:
        held = db.scalar(select(c.byte_length).where(entry)) or 0
        if held >= body.length:
            return body
        count, total, owner_count, owned = db.execute(select(
            func.count(), func.sum(c.byte_length), func.count().filter(own),
            func.sum(c.byte_length).filter(own)).select_from(slots).where(tenant)).one()
        extra = body.length - held
        if ((not held and (count >= 2048 or owner_count >= 512))
                or (total or 0) + extra > 4 * MAX_BYTES or (owned or 0) + extra > MAX_BYTES):
            raise HTTPException(403, "Browser quota exceeded")
        if held:
            db.execute(update(slots).where(entry).values(byte_length=body.length))
        else:
            db.execute(insert(slots).values(**values, byte_length=body.length))
        return body


@router.post("/allocate")
def allocate(request: Request, body: Allocation) -> Snapshot:
    with transaction(request, body) as registry:
        registry.allocate()
        return registry.snapshot()


@router.post("/observe")
def observe(request: Request, body: Located) -> Snapshot:
    with transaction(request, body) as registry:
        return registry.snapshot()


@router.post("/reference")
def reference(request: Request, body: Reference) -> Snapshot:
    with transaction(request, body) as registry:
        registry.reference()
        return registry.snapshot()


@router.post("/retire")
def retire(request: Request, body: Retirement) -> Snapshot:
    with transaction(request, body) as registry:
        registry.retire()
        return registry.snapshot()


@router.post("/finish")
def finish(request: Request, body: Retirement) -> Snapshot:
    with transaction(request, body) as registry:
        registry.finish()
        return registry.snapshot()
