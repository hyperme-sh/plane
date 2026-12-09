"""Contract for two independently authenticated contenders in an isolated database."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='isolated PostgreSQL fixture required')
@pytest.mark.parametrize('mixed', [False, True])
def test_exclusive_capacity_and_fenced_replay(mixed):
    engine = create_engine(os.environ['TEST_DATABASE_URL'])
    sql_path = Path(__file__).resolve().parents[1] / 'deployment/shared-host-capacity.sql'
    slot, tenant, test_device, prod_device, test_lease, prod_lease = (uuid4() for _ in range(6))
    contenders = [
        ('fleet_test_fixture', test_device, test_lease),
        ('fleet_prod_fixture', prod_device, prod_lease),
    ]
    barrier = Barrier(2, timeout=10)

    def invoke(contender, operation, wait=False, tenant_id=tenant, *, wrong_kind=False):
        role, device, lease = contender
        if mixed and ((role == 'fleet_test_fixture') != wrong_kind):
            operation += '_certification'
        with engine.begin() as db:
            db.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION {role}')
            if wait:
                barrier.wait()
            return db.scalar(text(f'SELECT host_capacity.{operation}(:tenant, :device, :lease)'),
                             {'tenant': tenant_id, 'device': device, 'lease': lease})

    def pending(contender, *, wrong_kind=False):
        role, _, _ = contender
        operation = 'pending'
        if mixed and ((role == 'fleet_test_fixture') != wrong_kind):
            operation += '_certification'
        with engine.begin() as db:
            db.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION {role}')
            return db.execute(text(f'SELECT * FROM host_capacity.{operation}(:tenant)'),
                              {'tenant': tenant}).all()

    try:
        with engine.begin() as db:
            db.exec_driver_sql(sql_path.read_text(), execution_options={'no_parameters': True})
            if mixed:
                migration = sql_path.with_name('shared-host-capacity-certification.sql')
                db.exec_driver_sql(migration.read_text(), execution_options={'no_parameters': True})
            db.execute(text('INSERT INTO host_capacity.slot VALUES (:slot)'), {'slot': slot})
            for role, device, _ in contenders:
                db.exec_driver_sql(f'CREATE ROLE {role} NOLOGIN NOSUPERUSER')
                db.exec_driver_sql(f'GRANT USAGE ON SCHEMA host_capacity TO {role}')
                db.exec_driver_sql(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA host_capacity TO {role}')
                db.execute(text('INSERT INTO host_capacity.participant VALUES (:role, :tenant, :device, :slot)'),
                           {'role': role, 'tenant': tenant, 'device': device, 'slot': slot})
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(invoke, contender, 'reserve', True) for contender in contenders]
            won = [attempt.result(timeout=15) for attempt in attempts]
        assert sum(won) == 1
        winner = contenders[won.index(True)]
        loser = contenders[won.index(False)]
        assert invoke(winner, 'reserve')
        assert invoke(winner, 'owns')
        assert not invoke(loser, 'reserve')
        with pytest.raises(DBAPIError):
            invoke((loser[0], winner[1], winner[2]), 'release')
        with pytest.raises(DBAPIError):
            invoke(winner, 'reserve', tenant_id=uuid4())
        assert pending(winner) == [(winner[1], winner[2])]
        assert pending(loser) == []
        if mixed:
            assert pending(winner, wrong_kind=True) == []
            assert not invoke(winner, 'release', wrong_kind=True)
            assert invoke(winner, 'owns')
        assert invoke(winner, 'release')
        assert pending(winner) == []
        assert not invoke(winner, 'reserve')
        assert invoke(loser, 'reserve')
        assert not invoke(winner, 'release')
        assert invoke(loser, 'owns')
    finally:
        with engine.begin() as db:
            db.exec_driver_sql('DROP SCHEMA IF EXISTS host_capacity CASCADE')
            for role, _, _ in contenders:
                db.exec_driver_sql(f'DROP ROLE IF EXISTS {role}')
        engine.dispose()
