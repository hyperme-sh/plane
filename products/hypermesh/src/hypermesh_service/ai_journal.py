"""Durable scoped request claims; unknown model outcomes never replay inference."""
from contextlib import asynccontextmanager
from controlplane_accounting import AccountingError




class PostgresJournal:
    def __init__(self, dsn):
        self.dsn = dsn

    @asynccontextmanager
    async def transaction(self, scope, request_id, initial=None):
        import psycopg
        from psycopg.types.json import Jsonb
        key = (scope.tenant_id, scope.subject_id, request_id)
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=2) as conn:
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute("SELECT set_config('app.current_tenant_id',%s,true), set_config('app.current_subject_id',%s,true)", (scope.tenant_id, scope.subject_id))
                if initial is not None:
                    await conn.execute('INSERT INTO ai_accounting_requests VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING', (*key, Jsonb(initial)))
                cursor = await conn.execute('SELECT state FROM ai_accounting_requests WHERE tenant_id=%s AND subject_id=%s AND request_id=%s FOR UPDATE', key)
                result = await cursor.fetchone()
                if result is None:
                    raise AccountingError('not_found')
                row = result[0]
                yield row, conn
                await conn.execute('UPDATE ai_accounting_requests SET state=%s WHERE tenant_id=%s AND subject_id=%s AND request_id=%s', (Jsonb(row), *key))
        except psycopg.Error:
            raise AccountingError('unavailable') from None

    async def create(self, scope, request_id, initial):
        async with self.transaction(scope, request_id, initial) as (row, conn):
            return dict(row)

    async def read(self, scope, request_id):
        async with self.transaction(scope, request_id) as (row, conn):
            return dict(row)

    async def transition(self, scope, request_id, expected, update, *, strict=False):
        async with self.transaction(scope, request_id) as (row, conn):
            if row['stage'] == expected:
                row.update(update)
                if update.get("stage") == "complete":
                    await record_usage(conn, scope, request_id, row)
            elif strict:
                raise AccountingError('conflict')
            return dict(row)


async def record_usage(conn, scope, request_id, row):
    """Persist the measurement, budget outcome and immutable delivery in one commit."""
    from decimal import Decimal
    from uuid import UUID
    from controlplane_events.payloads.tokens_used import TokensUsedEvent
    from controlplane_events.contracts import validate_event_envelope
    from uuid import NAMESPACE_URL, uuid5
    from psycopg.types.json import Jsonb

    tenant, actor = scope.tenant_id, scope.subject_id
    inference = uuid5(NAMESPACE_URL, f'ai:{tenant}:{actor}:{request_id}')
    await conn.execute(
        """INSERT INTO plane_ai_budget_audit
           (tenant_id,operation_id,subject_id,status,unfunded_tokens) VALUES (%s,%s,%s,%s,%s)""",
        (tenant, inference, actor, row['accounting_status'], row['unfunded_tokens']))
    result = row['result']
    if result['outcome'] != 'complete':
        return
    event = uuid5(NAMESPACE_URL, f'ai-service:{tenant}:{inference}:tokens.used.v1')
    envelope = TokensUsedEvent(
        tenant_id=UUID(tenant), user_id=UUID(actor), model=row["model"],
        input_tokens=result["input_tokens"], output_tokens=result["output_tokens"],
        cost_usd=Decimal(0),
    ).wrap_envelope(service="ai-service", tenant_uuid=UUID(tenant), correlation_id=str(inference))
    validate_event_envelope(envelope)
    await conn.execute(
        """INSERT INTO plane_ai_usage
           (tenant_id,id,user_id,model,input_tokens,output_tokens)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (tenant, inference, actor, row["model"], result["input_tokens"], result["output_tokens"]))
    await conn.execute("INSERT INTO service_tenants VALUES (%s) ON CONFLICT DO NOTHING", (tenant,))
    await conn.execute(
        "INSERT INTO service_outbox(id,tenant_id,envelope) VALUES (%s,%s,%s)",
        (event, tenant, Jsonb(envelope.model_dump(mode="json"))))
