"""Tenant-owned peer declarations. Seeding never authorizes a capability."""
import json
import os
from contextlib import contextmanager
from threading import BoundedSemaphore
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import (Column, DateTime, ForeignKeyConstraint, JSON, MetaData,
                        String, Table, Uuid, insert, select, text, update)
from sqlalchemy.dialects.postgresql import JSONB
from hypermesh_service.peer_handshake import Policy, REQUEST_END, remaining

metadata = MetaData()
peers = Table(
    "hypermesh_peers", metadata,
    Column("tenant_id", String(36), primary_key=True),
    Column("public_key", String(44), primary_key=True),
    Column("url", String(2048), nullable=False),
    Column("compatibility", JSON().with_variant(JSONB, "postgresql"), nullable=False),
    Column("state", String(16), nullable=False, default="declared"),
    Column("last_handshake_at", DateTime(timezone=True)),
    Column("last_capabilities", JSON().with_variant(JSONB, "postgresql")),
    Column("last_refusal", String(32)),
    Column("last_status_read_at", DateTime(timezone=True)),
)
grants = Table(
    "hypermesh_peer_grants", metadata,
    Column("tenant_id", String(36), primary_key=True),
    Column("public_key", String(44), primary_key=True),
    Column("capability", String(64), primary_key=True),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("creator", String(128), nullable=False),
    ForeignKeyConstraint(["tenant_id", "public_key"],
                         ["hypermesh_peers.tenant_id", "hypermesh_peers.public_key"]),
)
lease_requests = Table(
    "hypermesh_peer_lease_requests", metadata,
    Column("tenant_id", String(36), primary_key=True),
    Column("public_key", String(44), primary_key=True),
    Column("idempotency_key", Uuid, primary_key=True),
    Column("request_id", Uuid, nullable=False, unique=True),
    Column("terms", JSON().with_variant(JSONB, "postgresql"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(["tenant_id", "public_key"],
                         ["hypermesh_peers.tenant_id", "hypermesh_peers.public_key"]),
)
CAPABILITIES = frozenset({"peer.handshake", "status.read", "lease.request"})


def grant_is_live(session, tenant, public_key, capability, now):
    return session.scalar(select(grants.c.capability).join(peers).where(
        grants.c.tenant_id == tenant, grants.c.public_key == public_key,
        grants.c.capability == capability, grants.c.expires_at > now,
        peers.c.state != "disabled")) is not None


class Inventory:
    def __init__(self, session_factory):
        self.session_factory = session_factory
        self.peer_admission = BoundedSemaphore(1)

    @contextmanager
    def transaction(self, tenant_id):
        tenant = str(UUID(str(tenant_id)))
        bounded = REQUEST_END.get() is not None
        if bounded and not self.peer_admission.acquire(blocking=False):
            raise TimeoutError("Peer database work busy")
        try:
            remaining()
            with self.session_factory() as session, session.begin():
                if session.bind.dialect.name == "postgresql":
                    if bounded:
                        session.execute(text("SELECT set_config('statement_timeout', :budget, true)"),
                                        {"budget": str(max(1, int(remaining() * 1000)))})
                    session.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                                    {"tenant": tenant})
                    if bounded:
                        if not session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:tenant, 103))"),
                                              {"tenant": tenant}):
                            raise TimeoutError("Peer tenant busy")
                    else:
                        session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:tenant, 103))"),
                                        {"tenant": tenant})
                remaining()
                yield session, tenant
                remaining()
        finally:
            if bounded:
                self.peer_admission.release()

    def seed(self, plane):
        Policy(plane)
        declarations = []
        for peer in plane["peers"]:
            origin = urlsplit(peer["url"])
            if (origin.scheme != "https" or not origin.hostname or origin.username
                or origin.password or origin.query or origin.fragment or origin.path not in ("", "/")
                or len(peer["url"]) > 2048):
                raise ValueError("Expected peer HTTPS origin")
            declarations.append(peer)
        with self.transaction(plane["tenant_id"]) as (session, tenant):
            for peer in declarations:
                scope = (peers.c.tenant_id == tenant) & (peers.c.public_key == peer["public_key"])
                fields = dict(url=peer["url"], compatibility={key: peer["plane"][key]
                    for key in ("environment", "repository", "version", "protocol_version")})
                if session.scalar(select(peers.c.public_key).where(scope)) is None:
                    session.execute(insert(peers).values(tenant_id=tenant,
                                    public_key=peer["public_key"], state="declared", **fields))
                else:
                    session.execute(update(peers).where(scope).values(**fields))

    def list(self, tenant_id):
        with self.transaction(tenant_id) as (session, tenant):
            return [dict(row) for row in session.execute(select(peers).where(
                peers.c.tenant_id == tenant).order_by(peers.c.public_key)).mappings()]

    def grant(self, tenant_id, public_key, capability, expires_at, creator):
        if capability not in CAPABILITIES or not creator or len(creator) > 128:
            raise ValueError("Invalid peer grant")
        if expires_at.tzinfo is None or expires_at <= datetime.now(UTC):
            raise ValueError("Expected future grant expiry")
        with self.transaction(tenant_id) as (session, tenant):
            scope = (peers.c.tenant_id == tenant) & (peers.c.public_key == public_key)
            if session.scalar(select(peers.c.public_key).where(scope)) is None:
                raise ValueError("Unknown peer")
            scope = (grants.c.tenant_id == tenant) & (grants.c.public_key == public_key) & (grants.c.capability == capability)
            fields = dict(expires_at=expires_at, creator=creator)
            if session.scalar(select(grants.c.capability).where(scope)) is None:
                session.execute(insert(grants).values(tenant_id=tenant, public_key=public_key,
                                                     capability=capability, **fields))
            else:
                session.execute(update(grants).where(scope).values(**fields))

    def allowed(self, tenant_id, public_key, capability, now=None):
        if capability not in CAPABILITIES:
            return False
        now = now or datetime.now(UTC)
        with self.transaction(tenant_id) as (session, tenant):
            return grant_is_live(session, tenant, public_key, capability, now)


def configured(persist):
    path = os.environ.get("HYPERMESH_PEER_PLANE_FILE")
    if not path:
        return None
    factory = getattr(persist, "session_factory", None)
    if factory is None:
        raise ValueError("Peer inventory requires owner database")
    raw = Path(path).read_bytes()
    if len(raw) > 1024 * 1024:
        raise ValueError("Peer declaration too large")
    plane = json.loads(raw)
    inventory = Inventory(factory)
    inventory.seed(plane)
    return inventory
