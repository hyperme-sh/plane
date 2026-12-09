"""Durable count commands; notifications never decide payment state."""
import uuid

from sqlalchemy import text
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.contracts import validate_event_envelope
from controlplane_events.outbox import enqueue
from hypermesh_service.meter_readings import MeterReadingError, record_sql, validate

EVENT = 'plane.lease.usage.recorded.v1'
UNITS = {'token_digest_count':'tokens', 'prompt_digest_count':'access'}


def terms(lease):
    intent = lease.get('creation_intent') or {}
    frozen = intent.get('meter_terms')
    if (not isinstance(frozen, dict) or intent.get('state') != 'confirmed'
            or not lease.get('contract_id') or not lease.get('billing_record_id')
            or lease.get('accounting_backend') or lease.get('self_use')
            or lease.get('payment_currency') != 'usd'):
        raise MeterReadingError('meter_terms_unavailable')
    return {'scope':{'tenant_id':str(lease['tenant_id']), 'subject_id':str(lease['renter_user_id'])},
            'resource':'lease:'+str(lease['id']), 'contract_id':str(lease['contract_id']),
            'meters':frozen['meters'], 'per_1k_token_cents':frozen['per_1k_token_cents']}


def command(lease, reading):
    bound = terms(lease)
    if reading['meter'] not in UNITS or reading['meter'] not in bound['meters']:
        raise MeterReadingError('undeclared_meter')
    return {'terms':bound, 'usage':{'scope':bound['scope'], 'resource':bound['resource'],
        'meter':reading['meter'], 'quantity':{'amount':reading['quantity'], 'unit':UNITS[reading['meter']]}}}


def notification(reading):
    body = {k:v for k,v in reading.items() if k != 'id'}
    body['reading_id'] = reading['id']
    result = ControlPlaneEventEnvelope(event_id=reading['id'], service='hypermesh-plane',
        tenant_id=uuid.UUID(reading['tenant_id']), event_type=EVENT, payload=body)
    validate_event_envelope(result)
    return result


def active(lease):
    if str(lease.get('status')) != 'active' or lease.get('failed_at') or lease.get('close_requested_at'):
        raise MeterReadingError('inactive_lease')


def record_pending(session, tenant_id, lease_id, *, meter, quantity, batch_id, gateway_id=None):
    import json
    validate(meter, quantity, batch_id)
    lease = session.execute(text('SELECT * FROM hypermesh_leases WHERE tenant_id=:tenant AND id=:lease FOR UPDATE'),
        {'tenant':tenant_id,'lease':lease_id}).mappings().first()
    if lease is None:return None
    original_gateway = (lease.get('creation_intent') or {}).get('meter_gateway_id')
    if gateway_id is not None and original_gateway is not None and original_gateway != str(gateway_id):
        raise MeterReadingError('gateway_not_assigned')
    prior = session.execute(text('''SELECT r.id FROM hypermesh_meter_readings r
        JOIN hypermesh_meter_forwards f ON f.reading_id=r.id AND f.tenant_id=r.tenant_id
        WHERE r.tenant_id=:tenant AND r.lease_id=:lease AND r.meter=:meter AND r.batch_id=:batch'''),
        {'tenant':tenant_id,'lease':lease_id,'meter':meter,'batch':batch_id}).first()
    if gateway_id is not None:
        from hypermesh_service.meter_admission import allow_buffered, require_current_sql
        admission=session.execute(text('SELECT gateway_id,meters FROM hypermesh_meter_admissions WHERE tenant_id=:tenant AND lease_id=:lease AND batch_id=:batch'),
            {'tenant':tenant_id,'lease':lease_id,'batch':batch_id}).mappings().first()
        legacy_replay = bool(prior and original_gateway==str(gateway_id))
        if prior and admission is None and original_gateway is None:
            legacy_replay = session.execute(text("SELECT id FROM hypermesh_tunnels WHERE tenant_id=:tenant AND lease_id=:lease AND assigned_gateway_id=:gateway AND status='allocated' FOR SHARE"),
                {'tenant':tenant_id,'lease':lease_id,'gateway':gateway_id}).first() is not None
        if not legacy_replay:
            allow_buffered({} if prior else lease,admission,gateway_id,meter)
        if not prior:
            require_current_sql(session,lease,{'tenant':tenant_id,'lease':lease_id,'gateway':gateway_id},
                {'gateway_id':str(gateway_id),'meters':[meter]})
    elif not prior:active(lease)
    if not prior and (lease.get('creation_intent') or {}).get('meter_terms',{}).get('trusted_runtime'):
        raise MeterReadingError('trusted_recovery_required')
    reading = record_sql(session, tenant_id, lease_id, meter=meter, quantity=quantity, batch_id=batch_id)
    if prior:return reading
    payload = command(lease, reading)
    envelope = notification(reading)
    session.execute(text('''INSERT INTO hypermesh_meter_forwards(tenant_id,lease_id,reading_id,command)
        VALUES (:tenant,:lease,:reading,CAST(:command AS jsonb))'''),
        {'tenant':tenant_id,'lease':lease_id,'reading':reading['id'],'command':json.dumps(payload)})
    enqueue(session, envelope, event_id=uuid.UUID(reading['id']))
    return reading


def relay_batch(engine, tenant_id, sender, *, limit=100):
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),{'tenant':str(tenant_id)})
        rows = db.execute(text('''SELECT reading_id,command FROM hypermesh_meter_forwards
            WHERE tenant_id=:tenant AND sent_at IS NULL ORDER BY created_at,reading_id
            LIMIT :limit FOR UPDATE SKIP LOCKED'''),{'tenant':tenant_id,'limit':limit}).all()
        for identifier,payload in rows:
            sender(str(identifier),payload)
            db.execute(text('UPDATE hypermesh_meter_forwards SET sent_at=now() WHERE tenant_id=:tenant AND reading_id=:id'),
                {'tenant':tenant_id,'id':identifier})
        return len(rows)


def finish_sql(session, tenant_id, lease_id, sender):
    lease = session.execute(text('SELECT * FROM hypermesh_leases WHERE tenant_id=:tenant AND id=:lease FOR UPDATE'),
        {'tenant':tenant_id,'lease':lease_id}).mappings().first()
    if lease is None:raise MeterReadingError('missing_lease')
    if str(lease['status']) == 'active' and not lease.get('failed_at') and not lease.get('close_requested_at'):
        raise MeterReadingError('lease_not_stopped')
    pending = session.scalar(text('''SELECT count(*) FROM hypermesh_meter_forwards
        WHERE tenant_id=:tenant AND lease_id=:lease AND sent_at IS NULL'''), {'tenant':tenant_id,'lease':lease_id})
    if pending:raise MeterReadingError('readings_pending')
    sender.settle(terms(lease))
    return {'status':'digest_settled'}


def enabled_lease(lease):
    intent = lease.creation_intent or {}
    return intent.get('state') == 'confirmed' and isinstance(intent.get('meter_terms'),dict)


async def finish(store, lease):
    from fastapi import HTTPException
    from httpx import HTTPError
    from starlette.concurrency import run_in_threadpool
    sender=getattr(store,'meter_sender',None)
    if sender is None:raise HTTPException(503,'Original meter payment configuration required')
    try:return await run_in_threadpool(store._persist.finish_meter,lease.tenant_id,lease.id,sender)
    except (MeterReadingError,RuntimeError,HTTPError) as exc:
        raise HTTPException(503,'Meter commands must drain before settlement') from exc
