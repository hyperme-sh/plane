"""Lease-owner replay receipts. Native payment settlement remains billing-idempotent."""
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Lock
from fastapi import HTTPException
from hypermesh_service.database_budget import VIOLATION_CONNECTIONS, pool_options

_engine_lock = Lock()

@contextmanager
def violation_operation(persist, tenant, lease, operation, action, reason):
    binding = json.dumps([str(lease), action, reason], separators=(',', ':'))
    lock_key = f'hypermesh-violation:{tenant}:{lease}'
    if hasattr(persist, 'rows'):
        lock = persist.__dict__.setdefault('_violation_locks', {}).setdefault(lock_key, Lock())
        if not lock.acquire(blocking=False):
            raise HTTPException(503, 'Lease enforcement in progress; retry')
        try:
            bucket = persist.rows.setdefault('violation_operations', {}).setdefault(str(tenant), {})
            row = bucket.setdefault(str(operation), {'binding': binding, 'completed': False})
            if row['binding'] != binding:
                raise HTTPException(409, 'Operation already binds a different violation')
            def complete(): row['completed'] = True
            yield {'completed': row['completed'], 'complete': complete}
        finally:
            lock.release()
        return
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    from hypermesh_service.models import HypermeshViolationOperation as Model
    with _engine_lock:
        engine = persist.__dict__.get('_violation_lock_engine')
        if engine is None:
            engine = create_engine(persist._session_factory.kw['bind'].url,
                                   **pool_options(VIOLATION_CONNECTIONS, timeout=0))
            persist._violation_lock_engine = engine
    try:
        connection = engine.connect()
    except PoolTimeout:
        raise HTTPException(503, 'Lease enforcement capacity busy; retry') from None
    with connection as guard:
        try:
            for key in sorted([lock_key, f'hypermesh-violation-operation:{tenant}:{operation}']):
                won = guard.scalar(text('SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))'), {'key': key})
                if not won:
                    raise HTTPException(503, 'Lease enforcement in progress; retry')
            with persist._session_factory() as session:
                session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {'tid': str(tenant)})
                row = session.get(Model, (tenant, operation))
                if row is None:
                    row = Model(tenant_id=tenant, operation_id=operation, lease_id=lease, binding=binding)
                    session.add(row)
                    session.commit()
                elif row.binding != binding:
                    raise HTTPException(409, 'Operation already binds a different violation')
                done = row.completed_at is not None
            def complete():
                with persist._session_factory() as session:
                    session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {'tid': str(tenant)})
                    row = session.get(Model, (tenant, operation))
                    row.completed_at = datetime.now(UTC)
                    session.commit()
            yield {'completed': done, 'complete': complete}
        finally:
            guard.rollback()
