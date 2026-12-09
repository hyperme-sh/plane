"""Boot serialization visits each tenant's rows once, including bypass roles."""

import uuid
from collections import Counter
from datetime import UTC, datetime

import pytest
from hypermesh_service.models import HypermeshJob
from hypermesh_service import persist as persistence
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import IntegrityError
from test_lease_heartbeat_loss_postgres import _tenant


@pytest.mark.parametrize("operation", ["snapshot", "hydrate"])
@pytest.mark.parametrize("bypass", [True, False], ids=["superuser", "rls_reader"])
def test_boot_copies_each_visible_job_once(migrated_postgres, monkeypatch, operation, bypass):
    tenants = [_tenant(migrated_postgres), _tenant(migrated_postgres)]
    identifiers = [uuid.uuid4(), uuid.uuid4()]
    admin = create_engine(migrated_postgres)
    role = "hydrate_reader_" + uuid.uuid4().hex
    try:
        with Session(admin) as session:
            for tenant, identifier in zip(tenants, identifiers, strict=True):
                session.add(HypermeshJob(id=identifier, tenant_id=tenant, device_id=uuid.uuid4(),
                    kind="instance_check", status="pending", created_at=datetime.now(UTC)))
            session.commit()
        if not bypass:
            with admin.begin() as connection:
                connection.execute(text(f"CREATE ROLE {role} NOBYPASSRLS"))
                connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
                connection.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}"))
        engine = create_engine(migrated_postgres, connect_args={} if bypass else {"options": f"-c role={role}"})
        errors = []
        event.listen(engine, "handle_error", lambda context: errors.append(str(context.original_exception)))
        try:
            persist = SqlPersistSession(sessionmaker(engine), engine=engine)
            copied = Counter()
            materialize = persistence._read_sql_payload
            def observe(table, row):
                if table == "jobs" and row.id in identifiers:
                    copied[str(row.id)] += 1
                return materialize(table, row)
            monkeypatch.setattr(persistence, "_read_sql_payload", observe)
            if operation == "snapshot":
                snapshot = persist.snapshot()
                for tenant, identifier, foreign in zip(tenants, identifiers, reversed(identifiers), strict=True):
                    bucket = snapshot["jobs"][str(tenant)]
                    assert str(identifier) in bucket
                    assert str(foreign) not in bucket
            else:
                store = HypermeshStore(persist)
                for tenant, identifier, foreign in zip(tenants, identifiers, reversed(identifiers), strict=True):
                    bucket = store.jobs_for(tenant)
                    assert bucket[identifier].id == identifier
                    assert foreign not in bucket
            # Count actual serialized rows, not SQL text or elapsed-time guesses.
            assert copied == Counter({str(identifier): 1 for identifier in identifiers})
        finally:
            engine.dispose()
            assert not errors, errors[0]
    finally:
        if not bypass:
            with admin.begin() as connection:
                connection.execute(text(f"DROP OWNED BY {role}"))
                connection.execute(text(f"DROP ROLE {role}"))
        admin.dispose()


def test_metadata_schema_requires_paired_lease_financial_clocks(migrated_postgres):
    admin = create_engine(migrated_postgres)
    tenant = _tenant(migrated_postgres)
    try:
        with admin.begin() as db:
            assert db.scalar(text("SELECT to_regclass('ix_hypermesh_leases_financial_due')")) is not None
            with pytest.raises(IntegrityError, match="ck_hypermesh_leases_financial_clock"):
                db.execute(text("""
                    INSERT INTO hypermesh_leases (
                        id, tenant_id, kind, status, renter_user_id, class_id, reserved_hours,
                        created_at, purpose, token_count, loaded_hours, financial_activity_at
                    ) VALUES (
                        :id, :tenant, 'p1_hardware', 'ended', :renter, 'agx-large', 1,
                        now(), 'renter', 0, 0, now()
                    )
                """), {"id": uuid.uuid4(), "tenant": tenant, "renter": uuid.uuid4()})
    finally:
        admin.dispose()
