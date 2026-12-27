"""Plane-owned audit and replay binding for internal quota grants."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from controlplane_accounting import AccountingError, Mutation, Quantity, Scope, organization_scope
from controlplane_accounting.backends import InternalBackend


@dataclass(frozen=True)
class Grant:
    tenant_id: UUID
    actor: str
    scope_kind: str
    scope_id: UUID
    quantity: Quantity
    reason: str
    key: str

    @property
    def scope(self) -> Scope:
        if self.scope_kind == "organization":
            return organization_scope(str(self.tenant_id), str(self.scope_id))
        return Scope(str(self.tenant_id), str(self.scope_id))


class QuotaGrants:
    def __init__(self, database_url: str):
        self.database_url = database_url

    async def grant(self, request: Grant):
        digest = sha256(request.key.encode()).digest()
        repository = _GrantRepository(self.database_url, request, digest)
        backend = InternalBackend(
            repository, authorize=lambda scope, op: op == "grant", units=("milliseconds", "tokens"),
        )
        mutation = Mutation(request.scope, "plane.quota-grant:" + digest.hex())
        return await backend.grant(mutation, request.quantity)


class _GrantRepository:
    """Give the accounting backend a scope transaction that also writes Plane's audit."""

    def __init__(self, database_url, request, digest):
        self.database_url = database_url
        self.request = request
        self.digest = digest

    @asynccontextmanager
    async def transaction(self, scope):
        if scope != self.request.scope:
            raise AccountingError("forbidden")
        try:
            async with await psycopg.AsyncConnection.connect(self.database_url, connect_timeout=2) as db:
                await db.execute("SET LOCAL statement_timeout = '10s'")
                await db.execute("SET LOCAL lock_timeout = '5s'")
                await db.execute(
                    "SELECT set_config('app.current_tenant_id', %s, true)", (scope.tenant_id,),
                )
                await self._bind_request(db)
                scope_key = (scope.tenant_id, scope.subject_id)
                await db.execute(
                    "INSERT INTO accounting_scope_state (tenant_id, subject_id, state) "
                    "VALUES (%s, %s, %s) ON CONFLICT (tenant_id, subject_id) DO NOTHING",
                    (*scope_key, Jsonb({})),
                )
                row = await db.execute(
                    "SELECT state FROM accounting_scope_state WHERE tenant_id=%s AND subject_id=%s FOR UPDATE",
                    scope_key,
                )
                state = (await row.fetchone())[0]
                yield state
                await db.execute(
                    "UPDATE accounting_scope_state SET state=%s WHERE tenant_id=%s AND subject_id=%s",
                    (Jsonb(state), *scope_key),
                )
        except psycopg.Error:
            raise AccountingError("unavailable") from None

    async def _bind_request(self, db):
        request = self.request
        key = (request.tenant_id, self.digest)
        payload = (
            request.scope_kind, request.scope_id, request.quantity.amount,
            request.quantity.unit, request.reason,
        )
        inserted = await db.execute(
            "INSERT INTO hypermesh_accounting_grant_audit "
            "(tenant_id, key_digest, actor, scope_kind, scope_id, amount, unit, reason) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, key_digest) DO NOTHING",
            (*key, request.actor, *payload),
        )
        if inserted.rowcount:
            return
        stored = await db.execute(
            "SELECT scope_kind, scope_id, amount, unit, reason "
            "FROM hypermesh_accounting_grant_audit WHERE tenant_id=%s AND key_digest=%s",
            key,
        )
        if await stored.fetchone() != payload:
            raise AccountingError("conflict")
