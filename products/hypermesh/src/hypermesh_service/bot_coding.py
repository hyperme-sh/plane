"""Owner-selected coding work on the existing serialized bot queue."""
import base64
import hashlib
import json
import ntpath
import posixpath
from copy import deepcopy
from uuid import uuid4

from hypermesh_service import bot_assignment as bots, bot_machine as machine


def workspace(value):
    if (not isinstance(value, str) or not 1 < len(value) <= 4096
            or any(ord(c) < 32 for c in value)):
        raise bots.Refused('Absolute workspace required')
    path = ntpath if ntpath.splitdrive(value)[0] else posixpath
    if not path.isabs(value) or path.normpath(value) != value or path.dirname(value) == value:
        raise bots.Refused('Normalized non-root workspace required')
    return value


def submission(value, state, identity, task_id):
    try:
        raw = base64.b64decode(value, validate=True)
        if not 1 <= len(raw) <= 48000:
            raise ValueError()
        def unique(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError()
                result[key] = item
            return result
        body = json.loads(raw, object_pairs_hook=unique)
        expected = dict(version=1, tenant_id=state['tenant_id'], bot_id=state['bot_id'],
            device_id=identity['device_id'], assignment_id=identity['assignment_id'],
            session_id=identity['session_id'], task_id=task_id)
        if not isinstance(body, dict) or set(body) != set(expected) | {'operation_id','class','destination','prompt','max_output_tokens'}:
            raise ValueError()
        if any(body[k] != v for k,v in expected.items()):
            raise ValueError()
        if bots._id(body['operation_id']) != body['operation_id'] or body['operation_id'] == '00000000-0000-0000-0000-000000000000':
            raise ValueError()
        for key, limit in [('class',128),('destination',256),('prompt',32000)]:
            if not isinstance(body[key],str) or not 1 <= len(body[key]) <= limit:
                raise ValueError()
        if type(body['max_output_tokens']) is not int or not 1 <= body['max_output_tokens'] <= 32768:
            raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise bots.Refused('Bounded machine submission required') from None
    return body, hashlib.sha256(raw).hexdigest()


def admit(state, *, tenant_id, owner_id, identity, task_id, project, submission_base64, now, max_output_tokens=None):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    machine.context(state, **identity, now=now)
    task_id = bots._id(task_id)
    project = workspace(project)
    body, digest = submission(submission_base64, state, identity, task_id)
    if max_output_tokens is not None and body['max_output_tokens'] > max_output_tokens:
        raise bots.Refused('Submission exceeds worker grant budget')
    payload = dict(version=1, workspace=project, device_id=identity['device_id'],
                   operation_id=body['operation_id'], request_sha256=digest,
                   submission_base64=submission_base64)
    return bots.dispatch(state, tenant_id=tenant_id, owner_id=owner_id,
        task_id=task_id, assignment_id=identity['assignment_id'], session_id=identity['session_id'],
        capability='coding', payload=payload, now=now, coding_admission=True)


def claim(state, *, identity, project, now, task_id=None, worker_generation=None):
    fact = machine.active_context(state, **identity, now=now)
    project = workspace(project)
    result = bots._copy(state, now)
    if any(t['status'] == 'delivered' for t in result['tasks'].values()):
        return result, dict(task=None, identity=fact)
    for task in result['tasks'].values():
        grant = task.get('worker_grant')
        if grant is not None and (
                task_id != task['id'] or worker_generation != grant['worker_generation']
                or grant['revoked'] or grant['scope']['expires_at_ms'] <= now * 1000):
            continue
        if task.get('continue_run_id'):
            run=result.get('coding_runs',{}).get(task['continue_run_id'])
            if run and run.get('worker_generation',1)>1 and worker_generation!=run['worker_generation']:continue
            if not run or run.get('worker_id',run['id']) is None or run['state']!='running' or run.get('stopped') or run['current']!=task['id'] or now>=run['deadline']:
                continue
        if (task['status'] == 'queued' and task['capability'] == 'coding'
                and (task_id is None or task['id']==bots._id(task_id))
                and task['assignment_id'] == identity['assignment_id']
                and task['session_id'] == identity['session_id']
                and task['payload']['device_id'] == identity['device_id']
                and task['payload']['workspace'] == project):
            task.update(status='delivered', connection_id=result['connection_id'],
                        editor_deadline=min(now+300, result['assignment']['expires_at'],
                            result.get('coding_runs',{}).get(task.get('continue_run_id'),{}).get('deadline',now+300)))
            if grant is not None:
                task['editor_deadline'] = min(task['editor_deadline'],
                                              grant['scope']['expires_at_ms'] / 1000)
            if 'forum' in task:
                task['delivery_id'] = str(uuid4())
            delivery = deepcopy(task)
            if grant is not None:
                delivery.pop('worker_grant')
                delivery['worker_generation'] = grant['worker_generation']
            return result, dict(task=delivery, identity=fact)
    return result, dict(task=None, identity=fact)
