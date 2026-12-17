"""The offline exporter uses a real read-only PostgreSQL credential."""
import importlib.util
from pathlib import Path
import uuid
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from testcontainers.postgres import PostgresContainer

spec = importlib.util.spec_from_file_location('handoff_export', Path(__file__).parents[1]/'scripts/export-obligation-handoff.py')
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def test_export_preserves_exact_historical_amounts_and_refuses_writer():
    with PostgresContainer('postgres:17.12-alpine@sha256:af0fdbc877fc571fd90e131fc083cd84b6ab35e2123a34192592c016cffb8428', driver='psycopg') as postgres:
        admin = create_engine(postgres.get_connection_url())
        tenant, lease, billing, org = [uuid.uuid4() for _ in range(4)]
        with admin.begin() as db:
            db.exec_driver_sql("CREATE ROLE handoff_reader LOGIN PASSWORD 'disposable-test-only' NOSUPERUSER NOBYPASSRLS")
            db.exec_driver_sql('CREATE SCHEMA plane_export')
            db.exec_driver_sql('''CREATE TABLE plane_export.hypermesh_leases (
                tenant_id uuid,id uuid,billing_record_id uuid,ended_at timestamptz,
                activated_at timestamptz,created_at timestamptz)''')
            db.exec_driver_sql('''CREATE TABLE plane_export.hypermesh_payouts (
                tenant_id uuid,lease_id uuid,host_org_id uuid,host_pubkey text,kind text,
                gross_cents bigint,processing_fee_cents bigint,platform_take_cents bigint,
                take_bps integer,net_cents bigint,net_usdc_atoms bigint)''')
            db.execute(text('INSERT INTO plane_export.hypermesh_leases VALUES (:tenant,:lease,:billing,now(),now(),now())'),
                       dict(tenant=tenant,lease=lease,billing=billing))
            db.execute(text("INSERT INTO plane_export.hypermesh_payouts VALUES (:tenant,:lease,:org,'wallet','p1_hardware',100,0,8,800,92,920000)"),
                       dict(tenant=tenant,lease=lease,org=org))
            db.exec_driver_sql('GRANT USAGE ON SCHEMA plane_export TO handoff_reader')
            db.exec_driver_sql('GRANT SELECT ON ALL TABLES IN SCHEMA plane_export TO handoff_reader')
        url = make_url(postgres.get_connection_url()).update_query_dict({'options':'-csearch_path=plane_export'})
        reader = create_engine(url.set(username='handoff_reader',password='disposable-test-only'))
        writer = create_engine(url)
        try:
            result = exporter.export(reader, tenant, 'a'*40)
            assert len(result['rows']) == 1
            assert result['rows'][0]['net_usdc_atoms'] == 920000
            assert result['rows'][0]['take_bps'] == 800
            assert result['rows'][0]['processing_fee_cents'] == 0
            assert exporter.export(reader, uuid.uuid4(), 'a'*40)['rows'] == []
            with pytest.raises(ValueError,match='read-only'):
                exporter.export(writer, tenant, 'a'*40)
            with writer.begin() as db:
                db.exec_driver_sql('DELETE FROM hypermesh_leases')
            with pytest.raises(ValueError,match='orphan'):
                exporter.export(reader, tenant, 'a'*40)
        finally:
            reader.dispose()
            writer.dispose()
            admin.dispose()
