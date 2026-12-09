"""Exact-operation admission on the existing owner-assigned bot row."""
from copy import deepcopy
import re
from hypermesh_service import bot_assignment as bots


class Refused(bots.Refused):
    pass


def bind(state, *, tenant_id, owner_id, device_id, owner_sub, organization_id, now, forum_id=None,
         require_shared_model_lease=False):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    if state['revoked']:
        raise Refused('Active bot required')
    if forum_id is None:
        if state['mode'] != 'interactive':
            raise Refused('Interactive bot required')
    elif (state['mode'] != 'container' or state['platform'] != 'linux'
          or state['capabilities'] != ['prompt'] or not re.fullmatch(r'[!-~]{1,256}', forum_id)):
        raise Refused('Forum prompt container required')
    binding = dict(device_id=bots._id(device_id), owner_sub=owner_sub,
                   organization_id=bots._id(organization_id))
    if forum_id is not None:
        binding['forum_id'] = forum_id
        if require_shared_model_lease:
            binding['require_shared_model_lease'] = True
    if not owner_sub or len(owner_sub) > 512:
        raise Refused('Named owner required')
    if state.get('container_binding') or state.get('machine_binding') not in (None, binding):
        raise Refused('Machine binding cannot be replaced')
    result = bots._copy(state, now)
    result['machine_binding'] = binding
    return result


def bind_container(state, *, tenant_id, owner_id, owner_sub, forum_id, now):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    if (state['revoked'] or state['mode'] != 'container' or state['platform'] != 'linux'
            or state['capabilities'] != ['prompt'] or not re.fullmatch(r'[!-~]{1,256}', forum_id)
            or not owner_sub or len(owner_sub) > 512):
        raise Refused('Active owned forum prompt container required')
    binding = {'owner_sub': owner_sub, 'forum_id': forum_id, 'renter_container': True}
    if state.get('machine_binding') or state.get('container_binding') not in (None, binding):
        raise Refused('Execution binding cannot be replaced')
    result = bots._copy(state, now)
    result['container_binding'] = binding
    return result


def execution_binding(state):
    return state.get('container_binding') or state.get('machine_binding')


def context(state, *, owner_sub, assignment_id, session_id, now, device_id=None, organization_id=None,
            forum_id=None, require_shared_model_lease=False, renter_container=False):
    assignment = bots._assignment(state, now)
    if renter_container:
        binding = {'forum_id': forum_id, 'owner_sub': owner_sub, 'renter_container': True}
        saved = state.get('container_binding')
    else:
        binding = dict(device_id=bots._id(device_id), owner_sub=owner_sub,
                       organization_id=bots._id(organization_id))
        if forum_id is not None:
            binding['forum_id'] = forum_id
            if require_shared_model_lease:
                binding['require_shared_model_lease'] = True
        saved = state.get('machine_binding')
    if saved != binding or assignment['id'] != assignment_id or assignment['session_id'] != session_id:
        raise Refused('Machine assignment differs')
    return dict(version=1, tenant_id=state['tenant_id'], owner_id=state['owner_id'],
                principal=owner_sub, organization_id=organization_id, device_id=device_id,
                bot_id=state['bot_id'], assignment_id=assignment_id, session_id=session_id,
                expires_at=min(assignment['expires_at'], now + 10))


def operation(state, *, identity, task_id, operation_id, request_sha256, command, now, actor=None, money_capable=False):
    """Caller authenticates machine and derives identity before this transition.

    Begin is never replayed, including after timeout or process restart. Check is
    read-only admission renewal; it cannot start another provider invocation.
    """
    context(state, **identity, now=now)
    if command not in ('begin', 'check', 'complete', 'cancel'):
        raise Refused('Invalid operation command')
    operation_id, task_id = bots._id(operation_id), bots._id(task_id)
    if not re.fullmatch(r'[a-f0-9]{64}', request_sha256):
        raise Refused('Request digest required')
    result = bots._copy(state, now)
    task = result['tasks'].get(task_id)
    if not task or task['capability'] not in ('prompt', 'coding') or task['assignment_id'] != identity['assignment_id'] or task['session_id'] != identity['session_id']:
        raise Refused('Assigned prompt task required')
    forum_id = execution_binding(result).get('forum_id')
    if forum_id and (not actor or actor.get('audience') != 'remote-agent'
                     or task.get('forum', {}).get('id') != forum_id
                     or task['forum']['kind'] != 'remote-agent'):
        raise Refused('Bound remote forum operation required')
    if task.get('continue_run_id'):
        run=result.get('coding_runs',{}).get(task['continue_run_id'])
        if not run or run.get('worker_id',run['id']) is None or task.get('worker_generation',1)!=run.get('worker_generation',1):raise Refused('Worker generation ended')
        if command=='begin' and 'money' in run['plan']['budgets'] and not money_capable:
            raise Refused('Worker monetary admission capability required')
    if task.get('forum', {}).get('kind') == 'remote-agent' and (
            not actor or actor.get('audience') != 'remote-agent'):
        raise Refused('Enrolled remote-agent operation required')
    grant = task.get('worker_grant')
    if (grant is not None and command != 'cancel'
            and (grant['revoked'] or grant['scope']['expires_at_ms'] <= now * 1000)):
        raise Refused('Worker grant ended')
    # Owner dispatch declares the exact request digest. A machine cannot choose
    # a different prompt, class, destination or limits under an existing task.
    expected_payload = {'version': 1, 'request_sha256': request_sha256}
    if task['capability'] == 'coding':
        expected_payload = task['payload']
        if (expected_payload['request_sha256'] != request_sha256
                or expected_payload['device_id'] != identity['device_id']
                or expected_payload['operation_id'] != operation_id or actor is not None):
            raise Refused('Coding target or operation differs')
    if task['payload'] != expected_payload:
        raise Refused('Prompt request differs from owner task')
    operations = result.setdefault('machine_operations', {})
    previous = operations.get(operation_id)
    binding = dict(task_id=task_id, request_sha256=request_sha256,
                   assignment_id=identity['assignment_id'], session_id=identity['session_id'])
    if actor is not None:
        binding['caller'] = actor
    if previous is not None and previous.get('caller') != actor:
        raise Refused('Operation caller differs')
    if command == 'begin':
        if previous is not None or len(operations) >= bots.MAX_TASKS or any(o['task_id'] == task_id for o in operations.values()):
            raise Refused('Operation already consumed or capacity reached')
        if task['status'] != 'delivered' or task.get('cancel_requested'):
            raise Refused('Task is not active')
        previous = {**binding, 'state': 'active', 'expires_at': min(now + 300, result['assignment']['expires_at'], task.get('editor_deadline', now + 300))}
        operations[operation_id] = previous
    elif previous is None or any(previous[k] != v for k, v in binding.items()):
        raise Refused('Operation binding differs')
    if command in ('begin', 'check', 'complete'):
        if previous['state'] != 'active' or now >= previous['expires_at'] or result['desired'] != 'running' or task['status'] != 'delivered' or task.get('cancel_requested') or not result['local_consent'] or task['connection_id'] != result['connection_id'] or result['heartbeat_at'] is None or not 0 <= now - result['heartbeat_at'] < bots.HEARTBEAT_SECONDS:
            raise Refused('Operation authority ended')
    if command == 'complete':
        previous['state'] = 'completed'
        if 'editor_deadline' in task and 'worker_grant' not in task:
            task['status'] = 'completed'
    if command == 'cancel':
        if previous['state']=='completed':raise Refused('Completed operation cannot be cancelled')
        previous['state'] = 'unknown'  # cancellation cannot promise no effect
        if 'editor_deadline' in task:
            task['status'] = 'unknown'
    fact = context(result, **identity, now=now)
    fact.update(operation_id=operation_id, task_id=task_id, request_sha256=request_sha256,
                state=previous['state'], expires_at=min(fact['expires_at'], previous['expires_at'],
                               result['heartbeat_at'] + bots.HEARTBEAT_SECONDS))
    run = result.get('coding_runs',{}).get(task.get('continue_run_id'))
    if run and 'money' in run['plan']['budgets']:
        fact['money_currency'] = run['plan']['budgets']['money']['currency']
    return result, fact


def admit_prompt(state, *, tenant_id, owner_id, identity, task_id, request_sha256, now):
    """Owner admits one exact editor turn on the existing queue and connection."""
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    fact = context(state, **identity, now=now)
    current = bots._copy(state, now)
    task_id = bots._id(task_id)
    if not re.fullmatch(r'[a-f0-9]{64}', request_sha256):
        raise Refused('Request digest required')
    if (current['desired'] != 'running' or not current['local_consent']
            or not current['connection_id'] or current['heartbeat_at'] is None
            or not 0 <= now-current['heartbeat_at'] < bots.HEARTBEAT_SECONDS
            or task_id in current['tasks']
            or any(t['status'] not in bots.TERMINAL for t in current['tasks'].values())):
        raise Refused('Assigned editor queue unavailable')
    current = bots.dispatch(current, tenant_id=tenant_id, owner_id=owner_id,
        task_id=task_id, assignment_id=identity['assignment_id'], session_id=identity['session_id'],
        capability='prompt', payload={'version':1,'request_sha256':request_sha256}, now=now)
    task = current['tasks'][task_id]
    task.update(status='delivered', connection_id=current['connection_id'],
                editor_deadline=min(now+300,current['assignment']['expires_at']))
    return current, dict(version=1, task_id=task_id, request_sha256=request_sha256,
                        assignment_id=identity['assignment_id'], session_id=identity['session_id'],
                        expires_at=min(fact['expires_at'],task['editor_deadline']))


def active_context(state, *, now, **identity):
    """Current consent for policy-reviewed local access, never a policy grant."""
    fact = context(state, now=now, **identity)
    if (state['desired'] != 'running' or not state['local_consent']
            or not state['connection_id'] or state['heartbeat_at'] is None
            or not 0 <= now-state['heartbeat_at'] < bots.HEARTBEAT_SECONDS):
        raise Refused('Active local assignment required')
    fact['expires_at'] = min(fact['expires_at'],state['heartbeat_at']+bots.HEARTBEAT_SECONDS)
    return fact
