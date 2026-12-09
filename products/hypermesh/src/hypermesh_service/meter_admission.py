"""Freeze batch identity while the signed ticket still permits starting work."""
import json
import uuid
from datetime import datetime, UTC
from sqlalchemy import text
from hypermesh_service.meter_readings import MeterReadingError


def document(tenant, lease, batch, gateway, meters):
    if not isinstance(meters, (list, tuple)) or not meters or len(meters)>2 or len(set(meters))!=len(meters) or any(m not in {'token_digest_count','prompt_digest_count'} for m in meters):
        raise MeterReadingError('undeclared_meter')
    return dict(tenant_id=str(tenant),lease_id=str(lease),batch_id=str(uuid.UUID(str(batch))),gateway_id=str(gateway),meters=sorted(meters))


def check(lease, ticket, assigned, doc):
    from hypermesh_service.meter_forwarding import active, terms
    active(lease)
    if (lease.get('creation_intent') or {}).get('meter_gateway_id',doc['gateway_id']) != doc['gateway_id']:
        raise MeterReadingError('gateway_not_assigned')
    if not assigned or not ticket or str(ticket['assigned_gateway_id'])!=doc['gateway_id']:
        raise MeterReadingError('gateway_not_assigned')
    expiry=ticket['exp']
    if isinstance(expiry,str):expiry=datetime.fromisoformat(expiry)
    if expiry <= datetime.now(UTC):raise MeterReadingError('ticket_expired')
    if not set(doc['meters']) <= set(terms(lease)['meters']):raise MeterReadingError('undeclared_meter')


def admit_sql(session, tenant, lease_id, *, batch_id, gateway_id, meters):
    doc=document(tenant,lease_id,batch_id,gateway_id,meters)
    params=dict(tenant=tenant,lease=lease_id,batch=doc['batch_id'],gateway=gateway_id)
    lease=session.execute(text('SELECT * FROM hypermesh_leases WHERE tenant_id=:tenant AND id=:lease FOR UPDATE'),params).mappings().first()
    if lease is None:return None
    prior=session.execute(text('SELECT gateway_id,meters FROM hypermesh_meter_admissions WHERE tenant_id=:tenant AND lease_id=:lease AND batch_id=:batch'),params).mappings().first()
    if prior:
        if str(prior['gateway_id'])!=doc['gateway_id'] or prior['meters']!=doc['meters']:raise MeterReadingError('conflicting_admission')
        return doc
    require_current_sql(session, lease, params, doc)
    session.execute(text('INSERT INTO hypermesh_meter_admissions(tenant_id,lease_id,batch_id,gateway_id,meters) VALUES (:tenant,:lease,:batch,:gateway,CAST(:meters AS jsonb))'),params|{'meters':json.dumps(doc['meters'])})
    return doc


def allow_buffered(lease, admission, gateway, meter):
    if admission is None or str(admission['gateway_id'])!=str(gateway) or meter not in admission['meters']:
        raise MeterReadingError('batch_not_admitted')
    if lease.get('ended_at') or lease.get('close_requested_at') or str(lease.get('status')) in {'ended','refunded','failed'}:
        raise MeterReadingError('inactive_lease')


def require_current_sql(session, lease, params, doc):
    ticket=session.execute(text('SELECT assigned_gateway_id,exp FROM hypermesh_tickets WHERE tenant_id=:tenant AND lease_id=:lease AND exp>clock_timestamp() FOR SHARE'),params).mappings().first()
    assigned=session.execute(text("SELECT id FROM hypermesh_tunnels WHERE tenant_id=:tenant AND lease_id=:lease AND assigned_gateway_id=:gateway AND status='allocated' FOR SHARE"),params).first()
    check(lease,ticket,assigned,doc)
