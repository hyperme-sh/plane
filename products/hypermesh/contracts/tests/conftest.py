"""Apply owner migrations only to a uniquely named disposable database."""
import os
import uuid
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from pathlib import Path

@pytest.fixture(scope='session')
def migrated_postgres():
    base = make_url(os.environ['TEST_DATABASE_URL']).set(drivername='postgresql+psycopg')
    name = 'binding_contract_' + uuid.uuid4().hex
    admin = create_engine(base, isolation_level='AUTOCOMMIT')
    target = base.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as cx:
            cx.execute(text(f'CREATE DATABASE "{name}"'))
        owner = create_engine(target)
        try:
            with owner.begin() as connection:
                connection.exec_driver_sql(Path(__file__).with_name('owner-binding.sql').read_text())
        finally:
            owner.dispose()
        yield target
    finally:
        with admin.connect() as cx:
            cx.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()

@pytest.fixture(scope='session')
def db_async_url(migrated_postgres):
    return make_url(migrated_postgres).set(drivername='postgresql+asyncpg').render_as_string(hide_password=False)

