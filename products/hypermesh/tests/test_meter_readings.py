"""Named readings preserve identity, tenant boundaries and declared terms."""
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from hypermesh_service.meter_readings import MeterReadingError, check_terms, validate
from hypermesh_service.persist import MemoryPersistSession


def fixture_store():
    tenant, lease = uuid.uuid4(), uuid.uuid4()
    owner = MemoryPersistSession({'leases': {str(tenant): {str(lease): {
        'contract_id': str(uuid.uuid4()),
        'creation_intent': {'state':'confirmed', 'meters':['token_digest_count']},
        'token_count': 91, 'loaded_hours': 2,
    }}}})
    return owner, tenant, lease


def test_concurrent_replay_and_restart_return_original():
    owner, tenant, lease = fixture_store()
    def write(_):
        return owner.record_meter_reading(tenant, lease, meter='token_digest_count', quantity=17, batch_id='batch-1')
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(write, range(12)))
    assert all(answer == answers[0] for answer in answers)
    restarted = MemoryPersistSession(owner.snapshot())
    assert restarted.record_meter_reading(tenant, lease, meter='token_digest_count', quantity=17, batch_id='batch-1') == answers[0]
    assert len(owner.rows['meter_readings'][str(tenant)]) == 1
    row = owner.rows['leases'][str(tenant)][str(lease)]
    assert (row['token_count'], row['loaded_hours']) == (91, 2)


def test_changed_quantity_and_undeclared_meter_write_nothing():
    owner, tenant, lease = fixture_store()
    owner.record_meter_reading(tenant, lease, meter='token_digest_count', quantity=0, batch_id='batch-1')
    before = owner.snapshot()
    with pytest.raises(MeterReadingError, match='conflicting_reading'):
        owner.record_meter_reading(tenant, lease, meter='token_digest_count', quantity=1, batch_id='batch-1')
    with pytest.raises(MeterReadingError, match='undeclared_meter'):
        owner.record_meter_reading(tenant, lease, meter='prompt_digest_count', quantity=1, batch_id='batch-2')
    assert owner.snapshot() == before
    assert owner.record_meter_reading(uuid.uuid4(), lease, meter='token_digest_count', quantity=1, batch_id='batch-1') is None


@pytest.mark.parametrize('quantity', [-1, True, False, 1.2, '1', None, 2**63])
def test_strict_quantities(quantity):
    with pytest.raises(MeterReadingError, match='invalid_quantity'):
        validate('token_digest_count', quantity, 'batch-1')


@pytest.mark.parametrize('batch', ['', 'with space', 'x'*129, None])
def test_strict_batches(batch):
    with pytest.raises(MeterReadingError, match='invalid_batch_id'):
        validate('token_digest_count', 1, batch)


def test_vocabulary_and_missing_terms_fail_closed():
    with pytest.raises(MeterReadingError, match='unknown_meter'):
        validate('tokens', 1, 'batch')
    with pytest.raises(MeterReadingError, match='undeclared_meter'):
        check_terms({'contract_id':str(uuid.uuid4())}, 'token_digest_count')
    for meter in ('wall_time', 'capacity_block', 'token_digest_count', 'prompt_digest_count'):
        validate(meter, 2**63-1, 'batch')
        check_terms({'contract_id':None}, meter)
