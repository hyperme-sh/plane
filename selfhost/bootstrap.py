"""Initialize the Plane schema and provision the separate authority database."""
import os
from pathlib import Path
from hypermesh_service.schema_startup import ensure_schema
from sqlalchemy import create_engine, event
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


def provision_authority(url):
    credentials = (
        ('authority_migration', 'authority-migration-url'),
        ('authority_runtime', 'authority-database-url'),
    )
    with psycopg.connect(url, autocommit=True) as db:
        db.execute('SELECT pg_advisory_lock(625790360)')
        with db.transaction():
            for role, secret in credentials:
                secret_url = (Path('/run/secrets') / secret).read_text().strip()
                password = conninfo_to_dict(secret_url)['password']
                if not db.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (role,)).fetchone():
                    db.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}').format(
                        sql.Identifier(role), sql.Literal(password)))
            db.execute('REVOKE CONNECT, TEMPORARY ON DATABASE hypermesh FROM PUBLIC')
            db.execute('GRANT CONNECT ON DATABASE hypermesh TO plane_runtime')
        if not db.execute("SELECT 1 FROM pg_database WHERE datname='contract_authority'").fetchone():
            db.execute('CREATE DATABASE contract_authority OWNER authority_migration')
        with db.transaction():
            db.execute('REVOKE ALL ON DATABASE contract_authority FROM PUBLIC')
            db.execute('GRANT CONNECT ON DATABASE contract_authority TO authority_runtime')
        with psycopg.connect(make_conninfo(url, dbname='contract_authority')) as authority_db:
            authority_db.execute('REVOKE ALL ON SCHEMA public FROM PUBLIC')
            authority_db.execute('GRANT USAGE ON SCHEMA public TO authority_runtime')
            authority_db.execute('ALTER DEFAULT PRIVILEGES FOR ROLE authority_migration IN SCHEMA public '
                                 'GRANT SELECT, INSERT ON TABLES TO authority_runtime')

url = os.environ['DATABASE_URL']
with psycopg.connect(url.replace('+psycopg', '').replace('+asyncpg', '')) as db:
    if not db.execute("SELECT 1 FROM pg_roles WHERE rolname='plane_owner'").fetchone():
        db.execute('CREATE ROLE plane_owner NOLOGIN NOSUPERUSER NOBYPASSRLS')
    db.execute('CREATE SCHEMA IF NOT EXISTS plane_owner AUTHORIZATION plane_owner')
    if not db.execute("SELECT 1 FROM pg_roles WHERE rolname='plane_runtime'").fetchone():
        db.execute(sql.SQL('CREATE ROLE plane_runtime LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}').format(sql.Literal(os.environ['RUNTIME_DB_PASSWORD'])))
    db.execute('ALTER ROLE plane_runtime SET search_path TO plane_owner,public')
    db.execute('GRANT USAGE ON SCHEMA plane_owner TO plane_runtime')
    db.execute('ALTER DEFAULT PRIVILEGES FOR ROLE plane_owner IN SCHEMA plane_owner GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO plane_runtime')
    db.execute('ALTER DEFAULT PRIVILEGES FOR ROLE plane_owner IN SCHEMA plane_owner GRANT USAGE,SELECT ON SEQUENCES TO plane_runtime')
engine = create_engine(url.replace('postgresql://', 'postgresql+psycopg://'))
@event.listens_for(engine, 'connect')
def owner_connection(connection, _):
    with connection.cursor() as cursor:
        cursor.execute('SET ROLE plane_owner')
        cursor.execute('SET search_path TO plane_owner,public')
    connection.commit()
try:
    ensure_schema(engine)
finally:
    engine.dispose()
provision_authority(url)
print('Plane schema and contract authority database ready')

state = Path('/state')
state.mkdir(mode=0o700, exist_ok=True)
state.chmod(0o700)
os.chown(state, 10001, 10001)
