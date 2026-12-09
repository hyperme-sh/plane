"""Dependency-free contract checks for the named-reading transaction."""
import importlib.util
from pathlib import Path
import uuid

import pytest

SOURCE = Path(__file__).resolve().parents[1] / 'products/hypermesh/src/hypermesh_service'
spec = importlib.util.spec_from_file_location('meter_contract', SOURCE / 'meter_readings.py')
meters = importlib.util.module_from_spec(spec)
spec.loader.exec_module(meters)


class Result:
    def __init__(self, row): self.row = row
    def mappings(self): return self
    def first(self): return self.row


class Session:
    def __init__(self, lease, prior=None, fail=False):
        self.lease, self.prior, self.fail = lease, prior, fail
        self.writes = []
        self.queries = []
    def execute(self, query, args):
        sql = str(query)
        self.queries.append((sql, args))
        if sql.startswith('SELECT contract_id'): return Result(self.lease)
        if sql.startswith('SELECT id,'): return Result(self.prior)
        if self.fail: raise RuntimeError('write failed')
        self.writes.append(args)


def test_owner_transaction_scope_and_returned_identity():
    tenant, lease = uuid.uuid4(), uuid.uuid4()
    session = Session({'contract_id':uuid.uuid4(), 'creation_intent':{
        'state':'confirmed', 'meters':['token_digest_count']}})
    result = meters.record_sql(session, tenant, lease, meter='token_digest_count', quantity=42, batch_id='batch')
    assert session.writes == [result]
    assert result['tenant_id'] == str(tenant) and result['lease_id'] == str(lease)
    assert result['quantity'] == 42
    assert 'FOR UPDATE' in session.queries[0][0]
    assert session.queries[0][1] == {'tenant':tenant, 'lease':lease}


def test_replay_conflict_and_missing_contract_terms():
    from datetime import datetime, UTC
    tenant, lease = uuid.uuid4(), uuid.uuid4()
    prior = dict(id=uuid.uuid4(), tenant_id=tenant, lease_id=lease, meter='token_digest_count',
                 quantity=42, batch_id='batch', created_at=datetime.now(UTC))
    session = Session({'contract_id':uuid.uuid4()}, prior)
    result = meters.record_sql(session, tenant, lease, meter='token_digest_count', quantity=42, batch_id='batch')
    assert result['id'] == str(prior['id']) and not session.writes
    with pytest.raises(meters.MeterReadingError, match='conflicting_reading'):
        meters.record_sql(session, tenant, lease, meter='token_digest_count', quantity=43, batch_id='batch')
    session.prior = None
    with pytest.raises(meters.MeterReadingError, match='undeclared_meter'):
        meters.record_sql(session, tenant, lease, meter='token_digest_count', quantity=42, batch_id='batch')
    assert not session.writes


@pytest.mark.parametrize('quantity', [-1, True, False, 1.5, '1', None, 2**63])
def test_invalid_input_never_reads_or_writes(quantity):
    session = Session(None)
    with pytest.raises(meters.MeterReadingError):
        meters.record_sql(session, uuid.uuid4(), uuid.uuid4(), meter='token_digest_count', quantity=quantity, batch_id='batch')
    assert not session.queries


def test_write_failure_is_not_acknowledged():
    session = Session({'contract_id':None}, fail=True)
    with pytest.raises(RuntimeError, match='write failed'):
        meters.record_sql(session, uuid.uuid4(), uuid.uuid4(), meter='prompt_digest_count', quantity=0, batch_id='batch')
    assert not session.writes
