"""Conditional usage increment on PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text

from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore

pytestmark = pytest.mark.integration


def _tenant(url: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO tenants (id, name, is_active) VALUES (:id, :name, true)"),
                {"id": tenant_id, "name": f"lease-usage-{tenant_id}"},
            )
    finally:
        engine.dispose()
    return tenant_id


def _active_lease(migrated_postgres: str):
    tenant_id = _tenant(migrated_postgres)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    now = datetime.now(UTC)
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id="llama-3.1-8b-q4",
        device_id=uuid.uuid4(),
        reserved_hours=1,
        created_at=now,
        activated_at=now,
        billing_record_id=uuid.uuid4(),
        gross_cents=1000,
    )
    from native_lease_identity import seed_identity
    seed_identity(migrated_postgres, lease)
    writer.leases_for(tenant_id)[lease.id] = lease
    return tenant_id, writer, lease


def test_usage_increments_only_while_active(migrated_postgres: str) -> None:
    tenant_id, writer, lease = _active_lease(migrated_postgres)
    stale = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert stale.leases_for(tenant_id)[lease.id].status is LeaseStatus.ACTIVE

    assert writer.add_lease_usage(tenant_id, lease.id, tokens=100, loaded_hours=1)
    assert stale.add_lease_usage(tenant_id, lease.id, tokens=50, loaded_hours=0)
    assert stale.leases_for(tenant_id)[lease.id].usage.token_count == 150

    assert writer.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.ACTIVE, status=LeaseStatus.REFUNDED
    )
    assert not stale.add_lease_usage(tenant_id, lease.id, tokens=999, loaded_hours=9)
    stored = HypermeshStore(SqlPersistSession.from_url(migrated_postgres)).leases_for(tenant_id)[
        lease.id
    ]
    assert stored.status is LeaseStatus.REFUNDED
    assert (stored.usage.token_count, stored.usage.loaded_hours) == (150, 1)

@pytest.fixture(scope="module")
def token_postgres(migrated_postgres):
    from hypermesh_service.owner_version import token_attempt_upgrade_text
    engine = create_engine(migrated_postgres)
    try:
        with engine.begin() as db:
            db.exec_driver_sql(token_attempt_upgrade_text())
    finally:
        engine.dispose()
    return migrated_postgres


def test_token_receipt_replay_across_replicas(token_postgres):
    migrated_postgres = token_postgres
    from concurrent.futures import ThreadPoolExecutor
    tenant, writer, lease = _active_lease(migrated_postgres)
    attempt, other = uuid.uuid4(), uuid.uuid4()
    hold = dict(task="t", step="s", model="m", recipe="a"*64, input_source="tokenizer", input_tokens=8, output_tokens=12)
    receipt = dict(model="m", recipe="a"*64, execution_id="completion-1", input_tokens=8, output_tokens=3)
    for key in (attempt, other):
        assert writer._persist.record_token_attempt(tenant, lease.id, key, hold, final=False)
    def deliver(_):
        replica = SqlPersistSession.from_url(migrated_postgres)
        return tuple(replica.record_token_attempt(tenant, lease.id, attempt, receipt, final=True))
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(deliver, range(2))) == [(hold, receipt)] * 2
    assert writer._persist.record_token_attempt(tenant, lease.id, other, receipt, final=True) is None
    assert writer._persist.record_token_attempt(tenant, lease.id, attempt, receipt | {"output_tokens": 4}, final=True) is None
    assert writer._persist.record_token_attempt(uuid.uuid4(), lease.id, attempt, receipt, final=True) is None


def test_token_model_revision_survives_replica_replay(token_postgres):
    migrated_postgres = token_postgres
    tenant, writer, lease = _active_lease(migrated_postgres)
    attempt = uuid.uuid4()
    hold = dict(task="t", step="s", model="m", model_revision="sha256:original",
                recipe="a"*64, input_source="tokenizer", input_tokens=8, output_tokens=12)
    final = dict(model="m", model_revision="sha256:original", recipe="a"*64,
                 execution_id="completion-revision", input_tokens=10, output_tokens=14,
                 cached_input_tokens=4, reasoning_tokens=6)
    assert writer._persist.record_token_attempt(tenant, lease.id, attempt, hold, final=False)
    replica = SqlPersistSession.from_url(migrated_postgres)
    assert replica.record_token_attempt(tenant, lease.id, attempt, final | {"model_revision": "other"}, final=True) is None
    missing = {k: v for k, v in final.items() if k != "model_revision"}
    assert replica.record_token_attempt(tenant, lease.id, attempt, missing, final=True) is None
    for _ in range(2):
        assert tuple(replica.record_token_attempt(tenant, lease.id, attempt, final, final=True)) == (hold, final)


@pytest.fixture(scope='module')
def meter_postgres(migrated_postgres):
    from pathlib import Path
    import hypermesh_service.meter_readings as module
    engine = create_engine(migrated_postgres)
    try:
        with engine.begin() as db:
            db.exec_driver_sql((Path(module.__file__).with_name('migrations') / '0017.sql').read_text())
    finally:
        engine.dispose()
    return migrated_postgres


def test_named_reading_is_durable_and_tenant_scoped(meter_postgres):
    from concurrent.futures import ThreadPoolExecutor
    from hypermesh_service.meter_readings import MeterReadingError
    tenant, writer, lease = _active_lease(meter_postgres)
    def write(_):
        owner = HypermeshStore(SqlPersistSession.from_url(meter_postgres))
        return owner.record_meter_reading(tenant, lease.id, meter='token_digest_count', quantity=17, batch_id='same-batch')
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(write, range(8)))
    assert all(answer == answers[0] for answer in answers)
    with pytest.raises(MeterReadingError, match='conflicting_reading'):
        writer.record_meter_reading(tenant, lease.id, meter='token_digest_count', quantity=18, batch_id='same-batch')
    assert writer.record_meter_reading(uuid.uuid4(), lease.id, meter='token_digest_count', quantity=17, batch_id='same-batch') is None
    owner = HypermeshStore(SqlPersistSession.from_url(meter_postgres))
    assert owner.leases_for(tenant)[lease.id].usage.token_count == 0


@pytest.fixture(scope='module')
def meter_forward_postgres(meter_postgres):
    from pathlib import Path
    import hypermesh_service.meter_forwarding as module
    engine=create_engine(meter_postgres)
    try:
        with engine.begin() as db:
            db.exec_driver_sql((Path(module.__file__).with_name('migrations')/'0018.sql').read_text())
            db.exec_driver_sql((Path(module.__file__).with_name('migrations')/'0019.sql').read_text())
    finally:engine.dispose()
    return meter_postgres


def test_meter_forward_transaction_and_lost_ack(meter_forward_postgres):
    from hypermesh_service.meter_forwarding import relay_batch
    from sqlalchemy.exc import IntegrityError
    tenant,writer,lease=_active_lease(meter_forward_postgres)
    lease=lease.model_copy(update={'contract_id':uuid.uuid4(),'payment_currency':'usd','creation_intent':{
        'state':'confirmed','meters':['token_digest_count'],
        'meter_terms':{'meters':['token_digest_count'],'per_1k_token_cents':15}}})
    writer.leases_for(tenant)[lease.id]=lease
    engine=create_engine(meter_forward_postgres)
    def count(table):
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),{'tenant':str(tenant)})
            return db.scalar(text(f'SELECT count(*) FROM {table} WHERE tenant_id=:tenant'),{'tenant':tenant})
    try:
        with engine.begin() as db:
            db.exec_driver_sql("ALTER TABLE service_outbox ADD CONSTRAINT reject_meter_test CHECK (envelope->>'event_type' <> 'plane.lease.usage.recorded.v1')")
        with pytest.raises(IntegrityError):
            writer._persist.record_pending_meter(tenant,lease.id,meter='token_digest_count',quantity=10,batch_id='one')
        assert count('hypermesh_meter_readings')==count('hypermesh_meter_forwards')==0
        with engine.begin() as db:db.exec_driver_sql('ALTER TABLE service_outbox DROP CONSTRAINT reject_meter_test')
        first=writer._persist.record_pending_meter(tenant,lease.id,meter='token_digest_count',quantity=10,batch_id='one')
        assert writer._persist.record_pending_meter(tenant,lease.id,meter='token_digest_count',quantity=10,batch_id='one')==first
        assert count('hypermesh_meter_readings')==count('hypermesh_meter_forwards')==1
        calls=[]
        def lost(identifier,body):calls.append((identifier,body));raise RuntimeError('lost ack')
        with pytest.raises(RuntimeError):relay_batch(engine,tenant,lost)
        assert relay_batch(engine,tenant,lambda identifier,body:calls.append((identifier,body)))==1
        assert calls[0]==calls[1]
        assert relay_batch(engine,tenant,lambda *args:None)==0
    finally:engine.dispose()
