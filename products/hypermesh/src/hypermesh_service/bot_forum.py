"""Admission and run control for owner-authorized squad forum intents."""
import hashlib
import json
import re
from uuid import UUID

from hypermesh_service import bot_assignment as bots, bot_coding, bot_machine, bot_worker_grants


def intent_id(tenant_id, forum_id, source_task_id):
    name = json.dumps(['s3rch-forum-intent-v1', tenant_id, forum_id, source_task_id],
                      ensure_ascii=True, separators=(',', ':'))
    raw = bytearray(hashlib.sha256(name.encode('ascii')).digest()[:16])
    raw[6] = (raw[6] & 0x0f) | 0x80
    raw[8] = (raw[8] & 0x3f) | 0x80
    return str(UUID(bytes=bytes(raw)))


def admit(state, *, tenant_id, owner_id, task_id, assignment_id, session_id,
          forum_id, source_task_id, principal, kind, now, request_sha256=None,
          workspace=None, submission_base64=None, worker_grant=None, delegation_id=None):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    host = bot_machine.execution_binding(state)
    if not host:
        raise bots.Refused('Forum execution binding required')
    if host.get('forum_id') and (host['forum_id'] != forum_id or kind != 'remote-agent'):
        raise bots.Refused('Bound remote forum intent required')
    identity = {**host, 'assignment_id': assignment_id, 'session_id': session_id}
    bot_machine.context(state, **identity, now=now)
    forum = dict(id=forum_id, source_task_id=source_task_id, principal=principal, kind=kind)
    existing = state['tasks'].get(task_id)
    if existing is not None and existing.get('forum') != forum:
        raise bots.Refused('Forum intent already bound to different task content')
    prior_delegation = existing.get('forum_delegation_id') if existing is not None else None
    if prior_delegation is not None and prior_delegation != delegation_id:
        raise bots.Refused('Forum intent already bound to another delegation')
    if kind == 'local':
        coding_scope = (worker_grant or {}).get('coding')
        updated = bot_coding.admit(state, tenant_id=tenant_id, owner_id=owner_id,
            identity=identity, task_id=task_id, project=workspace,
            submission_base64=submission_base64, now=now,
            max_output_tokens=coding_scope['max_output_tokens'] if coding_scope else None)
        bot_worker_grants.bind(updated, task_id=task_id, previous=existing,
                               grant=worker_grant, delegation_id=delegation_id, now=now)
    elif kind == 'remote-agent' and re.fullmatch(r'[a-f0-9]{64}', request_sha256 or ''):
        updated = bots.dispatch(state, tenant_id=tenant_id, owner_id=owner_id,
            task_id=task_id, assignment_id=assignment_id, session_id=session_id,
            capability='prompt', payload={'version': 1, 'request_sha256': request_sha256}, now=now)
    else:
        raise bots.Refused('Forum task admission differs')
    updated['tasks'][task_id]['forum'] = forum
    if existing is None and delegation_id is not None:
        updated['tasks'][task_id]['forum_delegation_id'] = delegation_id
    output = status(updated, task_id=task_id, now=now)
    grant = updated['tasks'][task_id].get('worker_grant')
    if grant is not None:
        output.update(worker_grant_id=grant['scope']['grant_id'],
                      worker_generation=grant['worker_generation'])
    return updated, output


def status(state, *, task_id, now):
    current = bots._copy(state, now)
    task = current['tasks'][task_id]
    return dict(version=1, tenant_id=current['tenant_id'], bot_id=current['bot_id'],
                assignment_id=task['assignment_id'], session_id=task['session_id'],
                task_id=task_id, forum=task['forum'], desired=current['desired'],
                status=task['status'])


def require_assignment(state, assignment_id, session_id, now):
    assignment = bots._assignment(state, now)
    if assignment['id'] != assignment_id or assignment['session_id'] != session_id:
        raise bots.Refused('Current forum assignment required')


def control(state, *, tenant_id, owner_id, task_id, forum_id, source_task_id,
            assignment_id, session_id, action, now):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    require_assignment(state, assignment_id, session_id, now)
    task = state['tasks'].get(task_id)
    if (not task or task.get('forum', {}).get('id') != forum_id
            or task['forum']['source_task_id'] != source_task_id
            or task['assignment_id'] != assignment_id or task['session_id'] != session_id):
        raise bots.Refused('Current forum assignment required')
    updated = (bots.control(state, tenant_id=tenant_id, owner_id=owner_id, action=action, now=now)
               if action else state)
    return updated, status(updated, task_id=task_id, now=now)


def publishable(state, *, task_id, assignment_id, session_id, delivery_id, forum_id,
                principal, now):
    """Validate inside the same serialized commit that accepts an update."""
    assignment = bots._assignment(state, now)
    current = bots._copy(state, now)
    task = current['tasks'].get(task_id)
    if (current['desired'] != 'running' or not current['local_consent']
            or not current['connection_id'] or current['heartbeat_at'] is None
            or not 0 <= now - current['heartbeat_at'] < bots.HEARTBEAT_SECONDS
            or assignment['id'] != assignment_id or assignment['session_id'] != session_id
            or not task or task['assignment_id'] != assignment_id or task['session_id'] != session_id
            or task.get('delivery_id') != bots._id(delivery_id)
            or task['connection_id'] != current['connection_id'] or task.get('editor_deadline', 0) <= now
            or task.get('cancel_requested') or task['status'] not in ('delivered', 'completed', 'failed')
            or not task.get('forum') or task['forum']['id'] != forum_id or task['forum']['principal'] != principal):
        raise bots.Refused('Current postable forum delivery required')
    return status(current, task_id=task_id, now=now)


def authorize_publication(state, *, task_id, assignment_id, session_id, delivery_id,
                          forum_id, principal, sequence, status, digest, now):
    """Order one exact status publication with owner controls under the bot lock."""
    fact = publishable(state, task_id=task_id, assignment_id=assignment_id, session_id=session_id,
                       delivery_id=delivery_id, forum_id=forum_id, principal=principal, now=now)
    if status not in ('completed', 'failed') or fact['status'] != status or sequence != 1:
        raise bots.Refused('Terminal forum update required')
    task = state['tasks'][task_id]
    saved = task.get('forum_publication')
    if saved is not None:
        if saved != digest:
            raise bots.Refused('Forum publication already has different content')
        return state
    changed = bots._copy(state, now)
    changed['tasks'][task_id]['forum_publication'] = digest
    return changed


def authorize_artifact_publication(state, *, task_id, assignment_id, session_id, delivery_id,
                                   forum_id, principal, delegation_id, artifact_kind, digest, now):
    fact = publishable(state, task_id=task_id, assignment_id=assignment_id, session_id=session_id,
                       delivery_id=delivery_id, forum_id=forum_id, principal=principal, now=now)
    task = state['tasks'][task_id]
    if fact['status'] != 'completed' or task.get('forum_delegation_id') != delegation_id:
        raise bots.Refused('Completed delivery and original delegation required')
    grant = task.get('worker_grant')
    if grant is not None:
        binding = bot_machine.execution_binding(state)
        if not binding:
            raise bots.Refused('Current worker binding required')
        bot_worker_grants.current(
            state, identity=dict(binding, assignment_id=assignment_id, session_id=session_id),
            project_id=forum_id, task_id=task_id, grant_id=grant['scope']['grant_id'],
            delivery_id=delivery_id, worker_generation=grant['worker_generation'], now=now, finishing=True,
        )
    if artifact_kind not in ('brief', 'workbook', 'preview') or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise bots.Refused('Artifact kind or digest differs')
    prior = task.get('artifact_publications', {}).get(artifact_kind)
    if prior is not None:
        if prior != digest:
            raise bots.Refused('Artifact publication already has different content')
        return state
    updated = bots._copy(state, now)
    updated['tasks'][task_id].setdefault('artifact_publications', {})[artifact_kind] = digest
    return updated


def control_current(state, *, tenant_id, owner_id, forum_id, principal, action, now):
    """The delegated forum control can only select its current registered scope."""
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    assignment = bots._assignment(state, now)
    candidates = (
        task for task in state['tasks'].values()
        if task['assignment_id'] == assignment['id'] and task['session_id'] == assignment['session_id']
        and task.get('forum', {}).get('id') == forum_id and task['forum']['principal'] == principal
    )
    task = max(candidates, key=lambda row: (row['created_at'], row['id']), default=None)
    if task is None:
        raise bots.Refused('Current forum assignment required')
    return control(state, tenant_id=tenant_id, owner_id=owner_id, task_id=task['id'],
                   forum_id=forum_id, source_task_id=task['forum']['source_task_id'],
                   assignment_id=assignment['id'], session_id=assignment['session_id'],
                   action=action, now=now)
