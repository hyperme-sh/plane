"""Serializable bot assignment policy, independent of transport and storage.

Callers serialize every transition under the bot's database row lock and commit
before returning its result. Never retry a desktop action after delivery: a
lost completion becomes unknown, not a second execution. Remote state can pause
or stop a bot but cannot grant local desktop consent.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import hmac
import json
import math
import re
import uuid

HEARTBEAT_SECONDS = 15
MAX_ASSIGNMENT_SECONDS = 3600
MAX_TASKS = 256
TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'unknown'})


class Refused(ValueError):
    """An invalid or unauthorized transition; no state has been committed."""


def _id(value):
    if not isinstance(value, str):
        raise Refused('UUID required')
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise Refused('UUID required') from None


def _time(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise Refused('Finite nonnegative time required')
    return value


def _secret(value):
    if not isinstance(value, str) or not re.fullmatch(r'hm_bot_[a-f0-9]{64}', value):
        raise Refused('Scoped bot credential required')
    return hashlib.sha256(value.encode()).hexdigest()


def enroll(*, bot_id, tenant_id, owner_id, secret, mode, platform, capabilities, now):
    """Owner and tenant must come from verified current identity authority."""
    if mode not in ('interactive', 'container'):
        raise Refused('Explicit deployment mode required')
    if platform not in ('linux', 'macos', 'windows'):
        raise Refused('Unsupported platform')
    if not isinstance(capabilities, list) or not capabilities or len(capabilities) > 32:
        raise Refused('Bounded capabilities required')
    if any(not isinstance(v, str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,63}', v) for v in capabilities):
        raise Refused('Invalid capability')
    if len(set(capabilities)) != len(capabilities):
        raise Refused('Duplicate capability')
    return dict(version=1, bot_id=_id(bot_id), tenant_id=_id(tenant_id), owner_id=_id(owner_id),
                credential_hash=_secret(secret), mode=mode, platform=platform,
                capabilities=sorted(capabilities), created_at=_time(now), revoked=False,
                desired='paused', heartbeat_at=None, connection_id=None, local_consent=False,
                assignment=None, assignment_ids=[], tasks={}, revision=0)


def _copy(state, now):
    _time(now)
    if state.get('version') != 1 or now < state['created_at']:
        raise Refused('Invalid state or clock')
    result = deepcopy(state)
    result['revision'] += 1
    if result['heartbeat_at'] is not None and now - result['heartbeat_at'] >= HEARTBEAT_SECONDS:
        result['local_consent'] = False
        for task in result['tasks'].values():
            if task['status'] == 'delivered':
                task['status'] = 'unknown'
    for task in result['tasks'].values():
        if task.get('editor_deadline') is not None and now >= task['editor_deadline'] and task['status'] == 'delivered':
            task['status'] = 'unknown'
    assignment = result['assignment']
    if assignment and now >= assignment['expires_at']:
        result['desired'] = 'paused'
        for task in result['tasks'].values():
            if task['status'] not in TERMINAL:
                task['status'] = 'unknown' if task['status'] == 'delivered' else 'cancelled'
    return result


def owner(state, *, tenant_id, owner_id):
    if state['tenant_id'] != _id(tenant_id) or state['owner_id'] != _id(owner_id):
        raise Refused('Bot owner required')


def agent(state, *, secret):
    if state['revoked'] or not hmac.compare_digest(state['credential_hash'], _secret(secret)):
        raise Refused('Bot credential revoked or invalid')


def assign(state, *, tenant_id, owner_id, session_id, assignment_id, expires_at, now):
    owner(state, tenant_id=tenant_id, owner_id=owner_id)
    _time(expires_at)
    if state['revoked'] or not now < expires_at <= now + MAX_ASSIGNMENT_SECONDS:
        raise Refused('Live bounded assignment required')
    result = _copy(state, now)
    if any(t['status'] == 'delivered' for t in result['tasks'].values()):
        raise Refused('Resolve delivered task before reassigning')
    if _id(assignment_id) in result['assignment_ids']:
        raise Refused('Assignment IDs cannot be reused')
    for task in result['tasks'].values():
        if task['status'] == 'queued':
            task['status'] = 'cancelled'
    if len(result['assignment_ids']) >= MAX_TASKS:
        raise Refused('Assignment history full; enroll a new bot')
    result['assignment_ids'].append(_id(assignment_id))
    result['assignment'] = dict(id=_id(assignment_id), session_id=_id(session_id), expires_at=expires_at)
    result['desired'] = 'paused'
    result['local_consent'] = False
    return result


def control(state, *, tenant_id, owner_id, action, now):
    owner(state, tenant_id=tenant_id, owner_id=owner_id)
    if action not in ('pause', 'stop', 'resume', 'revoke'):
        raise Refused('Unknown control')
    result = _copy(state, now)
    if state['revoked']:
        raise Refused('Bot is revoked')
    if action == 'resume':
        _assignment(result, now)
        result['desired'] = 'running'
    else:
        result['desired'] = 'stopped' if action in ('stop', 'revoke') else 'paused'
        if action == 'pause':
            for task in result['tasks'].values():
                if task['status'] == 'delivered' and task.get('forum', {}).get('kind') == 'remote-agent':
                    task['status'] = 'unknown'
        if action in ('stop', 'revoke'):
            result['local_consent'] = False
            for task in result['tasks'].values():
                if task['status'] not in TERMINAL:
                    task['status'] = 'unknown' if task['status'] == 'delivered' else 'cancelled'
        if action == 'revoke':
            result['revoked'] = True
    return result


def _assignment(state, now):
    _time(now)
    assignment = state['assignment']
    if state['revoked'] or assignment is None or now >= assignment['expires_at']:
        raise Refused('Assignment expired or absent')
    return assignment


def dispatch(state, *, tenant_id, owner_id, task_id, assignment_id, session_id, capability, payload, now, coding_admission=False):
    owner(state, tenant_id=tenant_id, owner_id=owner_id)
    assignment = _assignment(state, now)
    if assignment['id'] != _id(assignment_id) or assignment['session_id'] != _id(session_id):
        raise Refused('Task assignment differs')
    if capability == 'coding' and not coding_admission:
        raise Refused('Owner-bound coding admission required')
    if capability not in state['capabilities']:
        raise Refused('Capability not advertised')
    if not isinstance(payload, dict):
        raise Refused('Object payload required')
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise Refused('JSON payload required') from None
    if len(encoded.encode()) > 65536:
        raise Refused('Task exceeds size limit')
    task_id = _id(task_id)
    assignment_id, session_id = _id(assignment_id), _id(session_id)
    task = dict(id=task_id, assignment_id=assignment_id, session_id=session_id,
                capability=capability, payload=json.loads(encoded), status='queued',
                created_at=now, connection_id=None)
    existing = state['tasks'].get(task_id)
    if existing:
        if (any(existing[k] != task[k] for k in ('assignment_id', 'session_id', 'capability'))
                or json.dumps(existing['payload'], sort_keys=True, separators=(',', ':'), allow_nan=False) != encoded):
            raise Refused('Task ID already has different content')
        return deepcopy(state)
    if len(state['tasks']) >= MAX_TASKS:
        raise Refused('Task history full; enroll a new bot')
    result = _copy(state, now)
    result['tasks'][task_id] = task
    return result


def heartbeat(state, *, secret, connection_id, local_consent, now):
    agent(state, secret=secret)
    if type(local_consent) is not bool:
        raise Refused('Explicit local consent required')
    connection_id = _id(connection_id)
    if state['heartbeat_at'] is not None and now < state['heartbeat_at']:
        raise Refused('Heartbeat time moved backwards')
    result = _copy(state, now)
    if (result['connection_id'] != connection_id or (result['heartbeat_at'] is not None
            and now - result['heartbeat_at'] >= HEARTBEAT_SECONDS)):
        for task in result['tasks'].values():
            if task['status'] == 'delivered':
                task['status'] = 'unknown'
        # A restarted process cannot inherit interactive consent.
        local_consent = False
    if not local_consent:
        for task in result['tasks'].values():
            if task['status'] == 'delivered' and task.get('forum', {}).get('kind') == 'remote-agent':
                task['status'] = 'unknown'
    result.update(connection_id=connection_id, heartbeat_at=now, local_consent=local_consent)
    return result


def claim(state, *, secret, connection_id, now, forum_prompt=False):
    """Return (new state, one task or None); commit before returning the task."""
    agent(state, secret=secret)
    result = _copy(state, now)
    connection_id = _id(connection_id)
    if result['connection_id'] != connection_id:
        raise Refused('Current bot connection required')
    if (result['desired'] != 'running' or result['heartbeat_at'] is None
            or not 0 <= now - result['heartbeat_at'] < HEARTBEAT_SECONDS
            or not result['local_consent']):
        return result, None
    assignment = _assignment(result, now)
    if any(t['status'] == 'delivered' for t in result['tasks'].values()):
        return result, None
    for task in result['tasks'].values():
        if task['status'] == 'queued' and task['assignment_id'] == assignment['id'] and task['capability'] != 'coding':
            is_remote = task.get('forum', {}).get('kind') == 'remote-agent'
            if is_remote and not forum_prompt:
                continue
            task.update(status='delivered', connection_id=connection_id)
            if is_remote:
                task['editor_deadline'] = min(now + 300, assignment['expires_at'])
                task['delivery_id'] = str(uuid.uuid4())
            return result, deepcopy(task)
    return result, None


def finish(state, *, secret, connection_id, task_id, status, now):
    agent(state, secret=secret)
    if status not in ('completed', 'failed', 'cancelled'):
        raise Refused('Terminal task status required')
    result = _copy(state, now)
    connection_id = _id(connection_id)
    task = result['tasks'].get(_id(task_id))
    if task is None or task['connection_id'] != _id(connection_id) or result['connection_id'] != connection_id:
        raise Refused('Task connection differs')
    if task['capability'] == 'coding' or task.get('forum', {}).get('kind') == 'remote-agent':
        raise Refused('Conductor completion required')
    if task['status'] == status:
        return result
    if task['status'] != 'delivered':
        raise Refused('Task is no longer active')
    task['status'] = status
    return result


def cancel(state, *, tenant_id, owner_id, task_id, now):
    owner(state, tenant_id=tenant_id, owner_id=owner_id)
    result = _copy(state, now)
    task = result['tasks'].get(_id(task_id))
    if task is None:
        raise Refused('Unknown task')
    if task['status'] == 'queued':
        task['status'] = 'cancelled'
    elif task['status'] == 'delivered':
        # Cannot promise remote execution has stopped before acknowledgment.
        result['desired'] = 'paused'
        task['cancel_requested'] = True
    elif task['status'] == 'completed' and task.get('forum_delegation_id'):
        task['cancel_requested'] = True
    return result


def public_status(state, *, now):
    result = _copy(state, now)
    result['revision'] = state['revision']
    result.pop('credential_hash')
    result.pop('assignment_ids')
    result.pop('recreations', None)
    result.pop('machine_binding', None)
    result.pop('container_binding', None)
    result.pop('machine_operations', None)
    result.pop('phone_grants', None)
    result.pop('remote_agent_clients', None)
    result.pop('coding_runs', None)
    result.pop('selected_coding_run', None)
    result['online'] = (not result['revoked'] and result['heartbeat_at'] is not None
                        and 0 <= now - result['heartbeat_at'] < HEARTBEAT_SECONDS)
    private_task_fields = {'payload', 'forum_publication', 'artifact_publications', 'forum_delegation_id', 'worker_grant'}
    result['tasks'] = [{k: v for k, v in task.items() if k not in private_task_fields}
                       for task in result['tasks'].values()]
    return result


def recreate(state, *, tenant_id, owner_id, operation_id, action, bot_id,
             secret, session_id, assignment_id, now):
    """Called under the source row lock with freshly verified owner authority."""
    owner(state, tenant_id=tenant_id, owner_id=owner_id)
    current = _assignment(state, now)
    if action not in ('clone', 'restore') or (action == 'restore' and state['desired'] != 'stopped'):
        raise Refused('Stopped source required for restore')
    if state['mode'] != 'container' or state['platform'] != 'linux':
        raise Refused('Isolated Linux companion required')
    operation_id, bot_id, session_id, assignment_id = map(_id, (operation_id, bot_id, session_id, assignment_id))
    if any(value == str(uuid.UUID(int=0)) for value in (operation_id, bot_id, session_id, assignment_id)):
        raise Refused('Fresh nonzero identities required')
    if bot_id == state['bot_id'] or session_id == current['session_id'] or assignment_id in state['assignment_ids'] or _secret(secret) == state['credential_hash']:
        raise Refused('Fresh identity and credential required')
    previous = state.get('recreations', {})
    if operation_id in previous or len(previous) >= 128:
        raise Refused('Recreation already attempted or history full; inspect owned bots')
    child = enroll(bot_id=bot_id, tenant_id=tenant_id, owner_id=owner_id, secret=secret,
                   mode=state['mode'], platform=state['platform'], capabilities=list(state['capabilities']), now=now)
    child = assign(child, tenant_id=tenant_id, owner_id=owner_id, session_id=session_id,
                   assignment_id=assignment_id, expires_at=min(current['expires_at'], now + MAX_ASSIGNMENT_SECONDS), now=now)
    parent = _copy(state, now)
    parent.setdefault('recreations', {})[operation_id] = bot_id
    return parent, child
