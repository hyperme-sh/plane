"""Current generic and plane model fixture, without historical owner migrations."""
import os
from pathlib import Path

from sqlalchemy import create_engine
from controlplane_events.outbox import OUTBOX_DDL
from controlplane_events.owner_schema import COMMON_DDL, _REMEMBER_TENANT
from controlplane_events.inbox import INBOX_DDL
from controlplane_db.base import Base
import controlplane_db.models  # noqa: F401
import hypermesh_service.models  # noqa: F401


def migration_sql(name):
    bundle = os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA")
    directory = Path(bundle).parent if bundle else Path(__file__).resolve().parents[1] / "src/hypermesh_service/migrations"
    return (directory / name).read_text()


def create_current_schema(url):
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            db.exec_driver_sql(COMMON_DDL)
            db.exec_driver_sql(_REMEMBER_TENANT)
            Base.metadata.create_all(db)
            db.exec_driver_sql(OUTBOX_DDL)
            db.exec_driver_sql(INBOX_DDL)
            from hypermesh_service.owner_invariants import OWNER_INVARIANTS
            db.exec_driver_sql(OWNER_INVARIANTS)
            for table in Base.metadata.sorted_tables:
                if 'tenant_id' not in table.c:
                    continue
                quoted = db.dialect.identifier_preparer.quote(table.name)
                db.exec_driver_sql(f'CREATE TRIGGER remember_tenant AFTER INSERT OR UPDATE OF tenant_id ON {quoted} FOR EACH ROW EXECUTE FUNCTION remember_service_tenant()')
                predicate = "tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')"
                if table.c.tenant_id.nullable:
                    predicate = '(' + predicate + " OR (tenant_id IS NULL AND nullif(current_setting('app.current_tenant_id',true),'') IS NULL))"
                db.exec_driver_sql(f'ALTER TABLE {quoted} ENABLE ROW LEVEL SECURITY')
                db.exec_driver_sql(f'ALTER TABLE {quoted} FORCE ROW LEVEL SECURITY')
                db.exec_driver_sql(f'CREATE POLICY owner_tenant ON {quoted} USING ({predicate}) WITH CHECK ({predicate})')
            expired = "current_setting('app.safety_flag_retention',true) = 'on' AND coalesce(review_closed_at,created_at) < now() - interval '365 days'"
            for operation in ('SELECT', 'DELETE'):
                db.exec_driver_sql(f'CREATE POLICY safety_flag_retention_{operation.lower()} ON hypermesh_safety_flags FOR {operation} USING ({expired})')
            # Only non-model functions, triggers and retention state are replayed.
            # Current tables and columns already come from metadata above.
            db.exec_driver_sql(migration_sql('0025.sql'))
    finally:
        engine.dispose()
