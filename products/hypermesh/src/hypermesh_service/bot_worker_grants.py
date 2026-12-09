"""Scoped worker grants on the existing owner-admitted Squad task."""

from copy import deepcopy
from ipaddress import IPv4Address, IPv6Address
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hypermesh_service import bot_assignment as bots, bot_machine as machine

Project = Annotated[str, Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')]
Generation = Annotated[int, Field(strict=True, ge=1, le=bots.MAX_TASKS)]
Origin = Annotated[str, Field(min_length=9, max_length=256, pattern=r'^https://[!-~]+$')]


class ScopeModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CodingScope(ScopeModel):
    repository: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}$')
    issue_number: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    base_commit: str = Field(pattern=r'^[0-9a-f]{40}$')
    actions: list[Literal['checkout', 'push_branch', 'create_draft_pr', 'read_ci']] = Field(
        min_length=1, max_length=4,
    )
    allowed_destinations: list[Literal['https://github.com', 'https://api.github.com']] = Field(
        min_length=1, max_length=2,
    )
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=32768)]

    @model_validator(mode='after')
    def exact_scope(self):
        repo = self.repository.split('/')[1]
        if (repo in ('.', '..') or self.base_commit == '0' * 40
                or len(set(self.actions)) != len(self.actions)
                or len(set(self.allowed_destinations)) != len(self.allowed_destinations)):
            raise ValueError('Exact repository scope required')
        return self


def canonical_https_origin(value):
    origin = urlsplit(value)
    host = origin.hostname
    port = origin.port
    if not host or port == 0:
        raise ValueError('Canonical HTTPS origin required')
    if ':' in host:
        if '%' in host:
            raise ValueError('Unscoped host address required')
        authority = f'[{IPv6Address(host).compressed}]'
    elif re.fullmatch(r'[0-9.]+', host):
        authority = str(IPv4Address(host))
    else:
        labels = host.split('.')
        if (not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)
                or re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]*)', labels[-1])):
            raise ValueError('Canonical HTTPS origin required')
        authority = host
    if port is not None and port != 443:
        authority += f':{port}'
    if value != f'https://{authority}':
        raise ValueError('Canonical HTTPS origin required')
    return value


class BrowserScope(ScopeModel):
    browser_session_id: UUID
    allowed_origins: list[Origin] = Field(min_length=1, max_length=8)
    actions: list[Literal['navigate', 'read_text']] = Field(min_length=1, max_length=2)

    @model_validator(mode='after')
    def exact_scope(self):
        for origin in self.allowed_origins:
            canonical_https_origin(origin)
        if (not self.browser_session_id.int or len(set(self.allowed_origins)) != len(self.allowed_origins)
                or len(set(self.actions)) != len(self.actions)):
            raise ValueError('Exact browser scope required')
        return self


class Grant(ScopeModel):
    grant_id: UUID
    expires_at_ms: Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]
    coding: CodingScope | None = None
    browser: BrowserScope | None = None

    @model_validator(mode='after')
    def has_scope(self):
        if not self.grant_id.int or (self.coding is None and self.browser is None):
            raise ValueError('Worker grant ID and scope required')
        return self


def bind(state, *, task_id, previous, grant, delegation_id, now):
    """Bind once while admitting the task. Exact request retries keep the same grant."""
    saved = (previous or {}).get('worker_grant')
    if grant is None:
        if saved is not None:
            raise bots.Refused('Worker grant differs')
        return
    if previous is not None:
        if saved is None or saved['scope'] != grant or saved['delegation_id'] != delegation_id or saved['revoked']:
            raise bots.Refused('Worker grant differs or ended')
        return
    assignment = bots._assignment(state, now)
    expires_at = grant['expires_at_ms'] / 1000
    if not now < expires_at <= assignment['expires_at']:
        raise bots.Refused('Worker grant requires a deadline within the assignment')
    state['tasks'][task_id]['worker_grant'] = {
        'scope': grant, 'delegation_id': delegation_id, 'revoked': False,
        'worker_generation': len(state['assignment_ids']),
    }


def revoke(state, *, tenant_id, owner_id, task_id, grant_id, now):
    bots.owner(state, tenant_id=tenant_id, owner_id=owner_id)
    task = state['tasks'].get(task_id)
    grant = task.get('worker_grant') if task else None
    if grant is None or grant['scope']['grant_id'] != grant_id:
        raise bots.Refused('Worker grant differs')
    if grant['revoked']:
        return state
    updated = bots._copy(state, now)
    updated['tasks'][task_id]['worker_grant']['revoked'] = True
    return updated


def current(state, *, identity, project_id, task_id, grant_id, delivery_id, worker_generation,
            now, finishing=False):
    fact = machine.active_context(state, **identity, now=now)
    task = state['tasks'].get(task_id)
    grant = task.get('worker_grant') if task else None
    finished = finishing and grant is not None and grant.get('finished') and task['status'] == 'completed'
    if (grant is None or grant['revoked'] or grant['scope']['grant_id'] != grant_id
            or grant['worker_generation'] != worker_generation
            or len(state['assignment_ids']) != worker_generation
            or task['forum']['id'] != project_id or task['payload']['device_id'] != identity['device_id']
            or task['assignment_id'] != identity['assignment_id'] or task['session_id'] != identity['session_id']
            or (task['status'] != 'delivered' and not finished) or task.get('cancel_requested')
            or task.get('delivery_id') != delivery_id or task['connection_id'] != state['connection_id']):
        raise bots.Refused('Current worker grant required')
    expires_at_ms = min(int(fact['expires_at'] * 1000), int(task['editor_deadline'] * 1000),
                        grant['scope']['expires_at_ms'])
    if expires_at_ms <= now * 1000:
        raise bots.Refused('Current worker grant required')
    return task, {
        'version': 1, 'tenant_id': fact['tenant_id'], 'bot_id': fact['bot_id'],
        'device_id': identity['device_id'], 'assignment_id': identity['assignment_id'],
        'session_id': identity['session_id'], 'project_id': project_id, 'task_id': task_id,
        'source_task_id': task['forum']['source_task_id'], 'delivery_id': delivery_id,
        'worker_generation': worker_generation, 'workspace': task['payload']['workspace'],
        'expires_at_ms': expires_at_ms, 'grant': deepcopy(grant['scope']),
        'state': 'completed' if finished else 'active',
    }


def finish(state, *, task, fact, now):
    if fact['state'] == 'completed':
        return state, fact
    operation = state.get('machine_operations', {}).get(task['payload']['operation_id'])
    if operation is not None and operation['state'] != 'completed':
        raise bots.Refused('Model operation has not completed')
    updated = bots._copy(state, now)
    finished = updated['tasks'][task['id']]
    finished['status'] = 'completed'
    finished['worker_grant']['finished'] = True
    return updated, {**fact, 'state': 'completed'}
