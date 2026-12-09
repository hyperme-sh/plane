"""Durable lease facts; financial policy belongs to the payment consumer."""
import uuid
import json
from sqlalchemy import text
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.outbox import enqueue
from controlplane_events.payloads.lease_outcome import LeaseOutcome, LEASE_OUTCOME_V1


def enqueue_lease_outcome(session, tenant_id, lease_id):
    row = session.execute(text('''SELECT row_to_json(l) AS lease, d.usdc_pubkey AS wallet,
        COALESCE(l.host_org_id,d.host_org_id) AS host_org
        FROM hypermesh_leases l LEFT JOIN hypermesh_devices d
          ON d.tenant_id=l.tenant_id AND d.id=l.device_id
        WHERE l.tenant_id=:tenant AND l.id=:lease'''),
        {'tenant':tenant_id,'lease':lease_id}).mappings().first()
    result = outcome_from_row(row, tenant_id, lease_id)
    if result is None:
        return
    event_id, envelope = result
    previous = session.execute(text('SELECT envelope FROM service_outbox WHERE id=:id'), {'id':event_id}).scalar()
    if previous is not None:
        if previous != envelope.model_dump(mode='json'):
            raise ValueError('lease outcome identity reused with different facts')
        return
    enqueue(session,envelope,event_id=event_id)


def outcome_from_row(row, tenant_id, lease_id):
    if row is None:
        return None
    value = row['lease']
    if (value.get('creation_intent') or {}).get('meter_terms'):
        return  # Payment owns digest allocation; time-based payout facts do not apply.
    intent = value.get('creation_intent') or {}
    if 'funding_failed' in intent.get('provider_failures', []) and not value.get('activated_at'):
        return  # The provider declined funding before any host service began.
    if not value.get('billing_record_id'):
        return  # An unpaid provisional reservation has no payment outcome.
    status = value['status']
    if status == 'active' and value.get('activated_at'):
        outcome, delivered, observed = 'started', 0, value['activated_at']
    elif status in ('ended','failed','refunded') and value.get('ended_at'):
        outcome = 'ended' if status == 'ended' else 'failed'
        observed = value['ended_at']
        if status == 'failed':
            plan = (value.get('accounting_reconciliation') or {}).get('failure_settlement')
            if plan is not None:
                delivered = plan['delivered_cents']
            else:
                # Preserve the original event bytes/ID for pre-upgrade closures.
                from hypermesh_service.persist import _lease_from_row
                from hypermesh_service.leases import delivered_gross_cents
                lease = _lease_from_row(value)
                delivered = delivered_gross_cents(lease, now=lease.failed_at or lease.ended_at)
        else:
            delivered = int(value.get('gross_cents') or 0)
    else:
        return None
    if not row['host_org'] or (value.get('payment_currency') != 'usd' and not row['wallet']):
        # The paid transition was refused unless this identity existed. A key
        # removed afterwards must not roll the committed lifecycle write back.
        return None
    fact = LeaseOutcome.model_validate_json(json.dumps({
        'tenant_id':str(tenant_id),'lease_id':str(lease_id),
        'billing_record_id':value['billing_record_id'],'host_org_id':str(row['host_org']),
        'host_wallet':row['wallet'],'kind':value['kind'],'outcome':outcome,
        # Certification describes the admitted delivered interval, not the
        # host's current health after a failure or retirement.
        'certification':'passed' if value.get('activated_at') else 'unavailable',
        'delivered_cents':delivered,'observed_at':observed,
    }))
    event_id = uuid.uuid5(uuid.UUID(str(lease_id)), f'{outcome}:{observed}')
    envelope = ControlPlaneEventEnvelope(event_type=LEASE_OUTCOME_V1,service='hypermesh-plane',
        tenant_id=tenant_id,occurred_at=fact.observed_at,payload=fact.model_dump(mode='json'))
    return event_id, envelope
