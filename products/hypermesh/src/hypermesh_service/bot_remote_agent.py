"""Dedicated credentials and grants for enrolled remote-agent clients."""
import hashlib
import hmac
import re
from uuid import uuid4

from hypermesh_service import bot_assignment as bots, bot_machine as machines

MAX_CLIENTS = 32


def credential_digest(secret):
    if not isinstance(secret, str) or not re.fullmatch(r'hm_rag_[a-f0-9]{64}', secret):
        raise bots.Refused('Remote-agent credential required')
    return hashlib.sha256(secret.encode()).hexdigest()


def enroll(state, *, tenant_id, owner_id, owner_sub, device_id, enrollment_id, secret, now):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    host = machines.execution_binding(state)
    if state['revoked'] or not host or host['owner_sub'] != owner_sub:
        raise bots.Refused('Registered execution host owner required')
    result = bots._copy(state, now)
    clients = result.setdefault('remote_agent_clients', {})
    if len(clients) >= MAX_CLIENTS or device_id in clients:
        raise bots.Refused('Remote-agent enrollment unavailable')
    clients[bots._id(device_id)] = dict(
        enrollment_id=bots._id(enrollment_id), credential_hash=credential_digest(secret),
        host=host.copy(), grant=None,
    )
    return result


def grant(state, *, tenant_id, owner_id, owner_sub, device_id, enrollment_id,
          assignment_id, session_id, expires_at, revoke, now, squad=None):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    result = bots._copy(state, now)
    client = result.get('remote_agent_clients', {}).get(device_id)
    if not client or client['enrollment_id'] != enrollment_id or client['host']['owner_sub'] != owner_sub:
        raise bots.Refused('Remote-agent enrollment differs')
    if revoke:
        del result['remote_agent_clients'][device_id]
        return result
    assignment = bots._assignment(result, now)
    if (client['host'] != machines.execution_binding(result) or assignment['id'] != assignment_id
            or assignment['session_id'] != session_id
            or not now < expires_at <= assignment['expires_at']):
        raise bots.Refused('Live matching remote-agent assignment required')
    scope = dict(assignment_id=assignment_id, session_id=session_id, expires_at=expires_at)
    previous = client['grant']
    if (squad is not None and previous and previous.get('squad') == squad
            and all(previous[key] == value for key, value in scope.items())):
        return result
    client['grant'] = dict(id=str(uuid4()), **scope)
    if squad is not None:
        client['grant'].update(squad=squad, admitted_runs=0)
    return result


def authenticate(state, *, device_id, enrollment_id, secret):
    digest = credential_digest(secret)
    client = state.get('remote_agent_clients', {}).get(device_id)
    if (not client or client['enrollment_id'] != enrollment_id
            or not hmac.compare_digest(client['credential_hash'], digest)):
        raise bots.Refused('Remote-agent credential differs')
    return client


def operation(state, *, device_id, enrollment_id, secret, assignment_id, session_id,
              task_id, operation_id, request_sha256, command, now, model_lease_id=None,
              project_id=None, model_route=None, lease_expires_at=None):
    client = authenticate(state, device_id=device_id, enrollment_id=enrollment_id, secret=secret)
    grant = client['grant']
    if (not grant or grant['assignment_id'] != assignment_id or grant['session_id'] != session_id
            or now >= grant['expires_at'] or client['host'] != machines.execution_binding(state)):
        raise bots.Refused('Current remote-agent grant required')
    protected = bool(client['host'].get('require_shared_model_lease') or client['host'].get('renter_container'))
    if protected != (model_lease_id is not None):
        raise bots.Refused('Model lease differs from execution host policy')
    actor = {'audience': 'remote-agent', 'device_id': device_id, 'enrollment_id': enrollment_id, 'grant_id': grant['id']}
    if model_lease_id is not None:
        actor['model_lease_id'] = bots._id(model_lease_id)
    squad = grant.get('squad')
    if squad is not None:
        if (project_id, model_lease_id, model_route) != (
                squad['project_id'], squad['model_lease_id'], squad['model_route']):
            raise bots.Refused('Sponsor model grant scope differs')
        if command != 'cancel' and (lease_expires_at is None or now >= lease_expires_at):
            raise bots.Refused('Sponsor model lease expired')
        if command == 'begin' and grant['admitted_runs'] >= squad['max_runs']:
            raise bots.Refused('Sponsor model grant run limit reached')
        actor.update(project_id=project_id, model_route=model_route)
    elif project_id is not None or model_route is not None:
        raise bots.Refused('Sponsor model grant required')
    updated, fact = machines.operation(
        state, identity={**client['host'], 'assignment_id': assignment_id, 'session_id': session_id},
        task_id=task_id, operation_id=operation_id, request_sha256=request_sha256,
        command=command, now=now,
        actor=actor,
    )
    if squad is not None:
        run = updated['machine_operations'][operation_id]
        if command == 'begin':
            run['squad_reserved_until'] = min(run['expires_at'], grant['expires_at'], lease_expires_at)
            updated['remote_agent_clients'][device_id]['grant']['admitted_runs'] += 1
        if command == 'check' and now >= run['squad_reserved_until']:
            raise bots.Refused('Sponsor model operation expired')
        fact.update(project_id=project_id, model_route=model_route,
                    expires_at=min(fact['expires_at'], run['squad_reserved_until'],
                                   lease_expires_at or run['squad_reserved_until']))
    if model_lease_id is not None:
        fact['model_lease_id'] = model_lease_id
    return updated, {**fact, 'caller_device_id': device_id, 'caller_enrollment_id': enrollment_id,
                     'expires_at': min(fact['expires_at'], grant['expires_at'])}
