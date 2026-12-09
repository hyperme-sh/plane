"""Scheduled database coverage for the owner transaction contract."""

import uuid
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from hypermesh_service import transactional_events as events
from hypermesh_service.persist import SqlPersistSession
from test_transactional_events import projection

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "kind",
    [
        "lease_active",
        "lease_ended",
        "lease_failed",
        "device_enrolled",
        "device_deenrolled",
        "cert_passed",
        "cert_failed",
        "instance_failed",
    ],
)
@pytest.mark.parametrize("outcome", ["commit", "retry", "rollback", "insert_failure"])
def test_owned_projection_transaction(migrated_postgres, kind, outcome, monkeypatch):
    engine = create_engine(migrated_postgres)
    tenant, identifier = uuid.uuid4(), uuid.uuid4()
    table, payload = projection(kind)
    payload = dict(payload, tenant_id=str(tenant), id=str(identifier))
    with events.transition(table, identifier):
        event_id, _ = events.projected_event(table, payload)
    with engine.begin() as db:
        db.execute(
            text("INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)"),
            {"id": tenant, "name": f"outbox-{tenant}"},
        )

    class Transaction(Session):
        def commit(self):
            if outcome == "rollback":
                raise RuntimeError("rollback after outbox insert")
            super().commit()

    persistence = SqlPersistSession(lambda: Transaction(engine))
    if outcome == "insert_failure":
        original = events.enqueue

        def refuse(session, envelope, **kwargs):
            original(session, envelope, **kwargs)
            raise RuntimeError("outbox insert interrupted")

        monkeypatch.setattr(events, "enqueue", refuse)

    def write():
        with events.transition(table, identifier):
            persistence.upsert(table, tenant, identifier, payload)

    try:
        if outcome in ("rollback", "insert_failure"):
            with pytest.raises(RuntimeError):
                write()
        else:
            write()
            if outcome == "retry":
                write()
        with engine.connect() as db:
            db.execute(
                text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                {"tenant": str(tenant)},
            )
            count = int(outcome in ("commit", "retry"))
            assert (
                db.scalar(
                    text(f"SELECT count(*) FROM hypermesh_{table} WHERE id=:id"),
                    {"id": identifier},
                )
                == count
            )
            assert (
                db.scalar(
                    text(
                        "SELECT count(*) FROM service_outbox WHERE tenant_id=:tenant AND id=:id"
                    ),
                    {"tenant": tenant, "id": event_id},
                )
                == count
            )
    finally:
        engine.dispose()
