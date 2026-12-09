"""hypermesh_0060 safety flags on PostgreSQL, under forced row level security."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from current_schema import create_current_schema
from spanopticon_tests.fixtures.postgres import normalize_sync_sqlalchemy_url

from hypermesh_service.safety_flags import CSAM_RETENTION, NON_CSAM_RETENTION, SqlSafetyFlagStore, sweep_expired_flags

pytestmark = pytest.mark.integration


def _row(tenant, created_at, *, text_value="flagged"):
    return {
        "id": uuid.uuid4(),
        "tenant_id": tenant,
        "gateway_id": uuid.uuid4(),
        "lease_id": uuid.uuid4(),
        "subject": "pk_test",
        "door": "chat",
        "category": "self_harm",
        "action": "allow",
        "rule_id": "self_harm.intent",
        "classifier_version": "safety-rules-v1",
        "flagged_text": text_value,
        "occurred_at": created_at,
        "created_at": created_at,
        "review_closed_at": None,
        "reviewed_by": None,
        "review_outcome": None,
    }


def test_store_under_rls_is_tenant_scoped_idempotent_and_swept(postgres_container):
    server = normalize_sync_sqlalchemy_url(postgres_container.get_connection_url())
    name = "safety_flags_" + uuid.uuid4().hex[:8]
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
    admin.dispose()
    url = server.rsplit("/", 1)[0] + "/" + name
    create_current_schema(url)
    engine = create_engine(url)
    tenant, other = uuid.uuid4(), uuid.uuid4()
    role = "safety_app_" + uuid.uuid4().hex[:8]
    with engine.begin() as connection:
        for value in (tenant, other):
            connection.execute(
                text("INSERT INTO tenants (id, name, is_active) VALUES (:id, :name, true)"),
                {"id": value, "name": f"safety-{value}"},
            )
        connection.execute(text(f"CREATE ROLE {role} NOINHERIT NOBYPASSRLS LOGIN PASSWORD 'safetypass'"))
        connection.execute(text(f"GRANT SELECT, INSERT ON service_tenants TO {role}"))
        connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON hypermesh_safety_flags, safety_flag_retry_markers TO {role}")
        )
    limited = create_engine(make_url(url).set(username=role, password="safetypass"))
    try:
        store = SqlSafetyFlagStore(sessionmaker(limited, expire_on_commit=False))
        now = datetime.now(UTC)
        mine = _row(tenant, now)
        assert store.insert(mine) is True
        assert store.insert(mine) is False
        assert store.count_since(tenant, mine["lease_id"], now - timedelta(days=1)) == 1
        assert store.count_since(tenant, mine["lease_id"], now + timedelta(seconds=1)) == 0
        assert store.get(tenant, mine["id"])["text_withheld"] is False
        theirs = _row(other, now)
        assert store.insert(theirs) is True
        assert [row["id"] for row in store.list(tenant, state="all", limit=10)] == [mine["id"]]
        assert store.list(
            tenant, state="all", limit=10, before=(mine["created_at"], mine["id"])
        ) == []
        assert store.get(tenant, theirs["id"]) is None
        assert store.close(tenant, theirs["id"], reviewer="r", outcome="no_action", now=now) is None
        closed = store.close(tenant, mine["id"], reviewer="r", outcome="actioned", now=now)
        assert closed is not None and closed["review_outcome"] == "actioned"
        assert store.close(tenant, mine["id"], reviewer="r", outcome="actioned", now=now) is None
        assert store.list(tenant, state="open", limit=10) == []
        assert [row["id"] for row in store.list(tenant, state="closed", limit=10)] == []
        assert store.get(tenant, mine["id"]) is None
        assert store.insert(mine) is False
        assert store.get(tenant, mine["id"]) is None
        with limited.begin() as connection:
            assert connection.execute(text("SELECT count(*) FROM hypermesh_safety_flags")).scalar_one() == 0
            # The retention switch exposes nothing that is not already expired.
            connection.execute(text("SELECT set_config('app.safety_flag_retention', 'on', true)"))
            assert connection.execute(text("SELECT count(*) FROM hypermesh_safety_flags")).scalar_one() == 0

        old = now - NON_CSAM_RETENTION - timedelta(days=1)
        stale_open = _row(other, old)
        stale_closed = _row(tenant, old - timedelta(days=30))
        recent_closed = {**_row(tenant, now - timedelta(days=20)), "category": "csam"}
        for row in (stale_open, stale_closed, recent_closed):
            assert store.insert({**row, "created_at": now, "occurred_at": now})
            with engine.begin() as connection:
                connection.execute(text("UPDATE hypermesh_safety_flags SET created_at=:created,occurred_at=:created WHERE id=:id"),
                                   {"created": row["created_at"], "id": row["id"]})
        assert store.close(tenant, stale_closed["id"], reviewer="r", outcome="no_action", now=old) is None
        assert store.close(tenant, recent_closed["id"], reviewer="r", outcome="no_action", now=now)

        # Asking the sweep to look far ahead still deletes only rows that the
        # database itself sees as past retention.
        assert sweep_expired_flags(store, now + CSAM_RETENTION * 3) == 2
        assert store.get(other, stale_open["id"]) is None
        assert store.get(tenant, stale_closed["id"]) is None
        assert store.get(tenant, recent_closed["id"]) is not None
        assert store.get(tenant, mine["id"]) is None
        assert store.get(other, theirs["id"]) is not None
        assert sweep_expired_flags(store, now) == 0

        with pytest.raises(IntegrityError):
            store.insert(_row(tenant, now, text_value="x" * 16_385))

        # The daily cap holds under concurrency: count and insert are atomic
        # per lease, so exactly `cap` of many simultaneous flags keep text.
        from concurrent.futures import ThreadPoolExecutor

        lease = uuid.uuid4()
        burst = [{**_row(tenant, now), "lease_id": lease} for _ in range(12)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(
                pool.map(
                    lambda row: store.insert_capped(
                        row, cap=3, since=now - timedelta(days=1)
                    ),
                    burst,
                )
            )
        assert all(inserted for inserted, _ in results)
        assert sum(1 for _, withheld in results if not withheld) == 3
        kept = [store.get(tenant, row["id"]) for row in burst]
        assert sum(1 for row in kept if row["flagged_text"]) == 3
        assert sum(1 for row in kept if row["text_withheld"]) == 9

        # The cap lookup stops at the cap: it is a count over a LIMITed
        # subquery served by the (tenant_id, lease_id, created_at) index, so a
        # lease with many over-cap rows does not rescan them on every flag.
        assert store.count_since(tenant, lease, now - timedelta(days=1)) == 12
        assert store.count_since(tenant, lease, now - timedelta(days=1), limit=3) == 3
        statements: list[tuple[str, object]] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if "count(" in statement.lower():
                statements.append((statement, parameters))

        event.listen(limited, "before_cursor_execute", _capture)
        try:
            inserted, withheld = store.insert_capped(
                {**_row(tenant, now), "lease_id": lease}, cap=3, since=now - timedelta(days=1)
            )
        finally:
            event.remove(limited, "before_cursor_execute", _capture)
        assert inserted and withheld
        (statement, parameters), = statements
        assert "LIMIT" in statement.upper()
        assert 3 in (parameters.values() if isinstance(parameters, dict) else parameters)
        with engine.begin() as connection:
            connection.execute(text("ANALYZE hypermesh_safety_flags"))
            connection.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join(
                connection.exec_driver_sql("EXPLAIN " + statement, parameters).scalars()
            )
        assert "Limit" in plan
        assert "ix_hypermesh_safety_flags_lease" in plan
    finally:
        limited.dispose()
        with engine.begin() as connection:
            connection.execute(text(f"REVOKE ALL ON hypermesh_safety_flags, safety_flag_retry_markers, service_tenants FROM {role}"))
            connection.execute(text(f"DROP ROLE {role}"))
        engine.dispose()


def test_retention_upgrade_backfills_as_non_bypass_owner(postgres_container):
    """The upgrade owner must see pre-existing flags despite forced tenant RLS."""
    from pathlib import Path
    engine = create_engine(normalize_sync_sqlalchemy_url(postgres_container.get_connection_url()))
    suffix = uuid.uuid4().hex[:8]
    schema, owner = f"safety_upgrade_{suffix}", f"safety_owner_{suffix}"
    flag_id, tenant = uuid.uuid4(), uuid.uuid4()
    from current_schema import migration_sql
    ddl = migration_sql('0025.sql')
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE ROLE {owner} NOSUPERUSER NOBYPASSRLS")
            connection.exec_driver_sql(f"CREATE SCHEMA {schema} AUTHORIZATION {owner}")
            connection.exec_driver_sql(f"SET LOCAL ROLE {owner}")
            connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
            connection.exec_driver_sql("""CREATE TABLE hypermesh_safety_flags (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, category text NOT NULL,
                created_at timestamptz NOT NULL, occurred_at timestamptz NOT NULL,
                review_closed_at timestamptz, flagged_text text NOT NULL)""")
            connection.execute(text("INSERT INTO hypermesh_safety_flags VALUES (:id,:tenant,'self_harm',now(),now(),NULL,'private text')"), {"id": flag_id, "tenant": tenant})
            connection.exec_driver_sql("ALTER TABLE hypermesh_safety_flags ENABLE ROW LEVEL SECURITY")
            connection.exec_driver_sql("ALTER TABLE hypermesh_safety_flags FORCE ROW LEVEL SECURITY")
            connection.exec_driver_sql("CREATE POLICY owner_tenant ON hypermesh_safety_flags USING (tenant_id::text = current_setting('app.current_tenant_id',true))")
            for operation in ('SELECT', 'DELETE'):
                connection.exec_driver_sql(f"CREATE POLICY safety_flag_retention_{operation.lower()} ON hypermesh_safety_flags FOR {operation} USING (false)")
            assert connection.scalar(text("SELECT count(*) FROM hypermesh_safety_flags")) == 0
            connection.exec_driver_sql(ddl)
            assert connection.scalar(text("SELECT count(*) FROM safety_flag_retry_markers")) == 1
            assert connection.scalar(text("SELECT relforcerowsecurity FROM pg_class WHERE oid='hypermesh_safety_flags'::regclass")) is True
            assert connection.scalar(text("SELECT count(*) FROM hypermesh_safety_flags")) == 0
            connection.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            connection.execute(text("UPDATE hypermesh_safety_flags SET review_closed_at=now() WHERE id=:id"), {"id": flag_id})
            assert connection.scalar(text("SELECT count(*) FROM hypermesh_safety_flags")) == 0
            connection.execute(text("INSERT INTO hypermesh_safety_flags VALUES (:id,:tenant,'self_harm',now(),now(),NULL,'private text')"), {"id": flag_id, "tenant": tenant})
            assert connection.scalar(text("SELECT count(*) FROM hypermesh_safety_flags")) == 0
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            connection.exec_driver_sql(f"DROP ROLE IF EXISTS {owner}")
        engine.dispose()
