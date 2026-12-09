"""Explicit same-owner phone grants over existing assigned host operations."""
from uuid import uuid4
from hypermesh_service import bot_assignment as bots, bot_machine as machines


def grant(state, *, tenant_id, owner_id, device_id, enrollment_id,
          assignment_id, session_id, expires_at, now, revoke=False):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    assignment = bots._assignment(state, now)
    if assignment['id'] != assignment_id or assignment['session_id'] != session_id:
        raise bots.Refused('Phone grant assignment differs')
    if not state.get('machine_binding'):
        raise bots.Refused('Registered execution machine required')
    device_id, enrollment_id = bots._id(device_id), bots._id(enrollment_id)
    result = bots._copy(state, now)
    grants = result.setdefault('phone_grants', {})
    if revoke:
        grants.pop(device_id, None)
        return result
    bots._time(expires_at)
    if not now < expires_at <= assignment['expires_at']:
        raise bots.Refused('Phone grant expiry exceeds assignment')
    if device_id not in grants and len(grants) >= 32:
        raise bots.Refused('Phone grant capacity reached')
    grants[device_id] = dict(grant_id=str(uuid4()), enrollment_id=enrollment_id, assignment_id=assignment_id,
                             session_id=session_id, expires_at=expires_at)
    return result


def authority(state, *, client, assignment_id, session_id, now):
    bots.owner(state, tenant_id=client['tenant_id'], owner_id=client['owner_id'])
    grant = state.get('phone_grants', {}).get(client['device_id'])
    if (not grant or grant['enrollment_id'] != client['request_id']
            or grant['assignment_id'] != assignment_id or grant['session_id'] != session_id
            or now >= grant['expires_at']):
        raise bots.Refused('Current phone session grant required')
    host = state.get('machine_binding')
    if not host or host['owner_sub'] != client['owner_sub']:
        raise bots.Refused('Execution host owner differs')
    return host, grant


def admit_prompt(state, *, client, assignment_id, session_id, task_id, request_sha256, now):
    host, grant = authority(state, client=client, assignment_id=assignment_id,
                            session_id=session_id, now=now)
    updated, fact = machines.admit_prompt(state, tenant_id=client['tenant_id'],
        owner_id=client['owner_id'],
        identity={**host, 'assignment_id': assignment_id, 'session_id': session_id},
        task_id=task_id, request_sha256=request_sha256, now=now)
    # The owner handoff cannot outlive the phone grant used to authorize it.
    updated['tasks'][task_id]['editor_deadline'] = min(
        updated['tasks'][task_id]['editor_deadline'], grant['expires_at'])
    return updated, {**fact, 'expires_at': min(fact['expires_at'], grant['expires_at'])}


def operation(state, *, client, assignment_id, session_id, task_id, operation_id,
              request_sha256, command, now):
    host, grant = authority(state, client=client, assignment_id=assignment_id,
                            session_id=session_id, now=now)
    actor = dict(device_id=client['device_id'], enrollment_id=client['request_id'], grant_id=grant['grant_id'])
    updated, fact = machines.operation(state,
        identity={**host, 'assignment_id': assignment_id, 'session_id': session_id},
        task_id=task_id, operation_id=operation_id, request_sha256=request_sha256,
        command=command, now=now, actor=actor)
    return updated, {**fact, 'caller_device_id': client['device_id'],
                     'caller_enrollment_id': client['request_id'],
                     'expires_at': min(fact['expires_at'], grant['expires_at'])}
