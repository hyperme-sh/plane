"""Owner-local named readings; transport and forwarding are separate concerns."""
from datetime import UTC, datetime
import re
import uuid

METERS = frozenset({'wall_time', 'capacity_block', 'token_digest_count', 'prompt_digest_count'})
MAX_QUANTITY = 2**63 - 1


class MeterReadingError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def validate(meter, quantity, batch_id):
    if meter not in METERS:
        raise MeterReadingError('unknown_meter')
    if type(quantity) is not int or not 0 <= quantity <= MAX_QUANTITY:
        raise MeterReadingError('invalid_quantity')
    if not isinstance(batch_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}', batch_id):
        raise MeterReadingError('invalid_batch_id')


def check_terms(lease, meter):
    if lease.get('contract_id') is not None:
        intent = lease.get('creation_intent') or {}
        if intent.get('state') != 'confirmed' or meter not in intent.get('meters', []):
            raise MeterReadingError('undeclared_meter')


def new_reading(tenant_id, lease_id, meter, quantity, batch_id):
    return dict(id=str(uuid.uuid4()), tenant_id=str(tenant_id), lease_id=str(lease_id),
                meter=meter, quantity=quantity, batch_id=batch_id,
                created_at=datetime.now(UTC).isoformat())


def replay(reading, quantity):
    if reading['quantity'] != quantity:
        raise MeterReadingError('conflicting_reading')
    return dict(reading)


def record_sql(session, tenant_id, lease_id, *, meter, quantity, batch_id):
    """Use the caller's transaction so a later forward row can commit with it."""
    from sqlalchemy import text
    validate(meter, quantity, batch_id)
    lease = session.execute(text('''SELECT contract_id,creation_intent FROM hypermesh_leases
        WHERE tenant_id=:tenant AND id=:lease FOR UPDATE'''),
        {'tenant':tenant_id, 'lease':lease_id}).mappings().first()
    if lease is None:
        return None
    args = {'tenant':tenant_id, 'lease':lease_id, 'meter':meter, 'batch':batch_id}
    prior = session.execute(text('''SELECT id,tenant_id,lease_id,meter,quantity,batch_id,created_at
        FROM hypermesh_meter_readings WHERE tenant_id=:tenant AND lease_id=:lease
        AND meter=:meter AND batch_id=:batch'''), args).mappings().first()
    if prior:
        result = dict(prior)
        for key in ('id', 'tenant_id', 'lease_id'):
            result[key] = str(result[key])
        result['created_at'] = result['created_at'].isoformat()
        return replay(result, quantity)
    check_terms(lease, meter)
    result = new_reading(tenant_id, lease_id, meter, quantity, batch_id)
    session.execute(text('''INSERT INTO hypermesh_meter_readings
        (id,tenant_id,lease_id,meter,quantity,batch_id,created_at)
        VALUES (:id,:tenant_id,:lease_id,:meter,:quantity,:batch_id,:created_at)'''), result)
    return result
