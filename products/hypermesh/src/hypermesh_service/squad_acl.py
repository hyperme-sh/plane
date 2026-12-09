"""Read agent delegations from the ACL service snapshot API."""
from __future__ import annotations

import os
import time
from typing import Any
from uuid import UUID

import httpx
from fastapi import HTTPException

from hypermesh_service.squad_sociacl import (
    DELEGATION_ID_RE,
    ParsedDelegation,
    agent_delegation_bytes,
    delegation_id,
    enrollment_nonce_prefix,
    verify_sea_signature,
)

FORUM_READ_SCOPE = 'forum:read'


class SquadAclMisconfigured(HTTPException):
    def __init__(self):
        super().__init__(503, 'Squad ACL delegation source unavailable')


def _acl_config() -> tuple[str, str, str, str, str]:
    origin = os.environ.get('SQUAD_ACL_ORIGIN', '').rstrip('/')
    tenant = os.environ.get('SQUAD_ACL_TENANT', '')
    scope = os.environ.get('SQUAD_ACL_SCOPE', '')
    api_key = os.environ.get('SQUAD_ACL_API_KEY', '')
    audience = os.environ.get('SQUAD_S3RCH_ORIGIN', '').rstrip('/')
    if not all([origin.startswith('https://'), tenant, scope, api_key, audience.startswith('https://')]):
        raise SquadAclMisconfigured()
    try:
        UUID(tenant)
    except ValueError:
        raise SquadAclMisconfigured() from None
    return origin, tenant, scope, api_key, audience


def _parse_delegation_row(raw: dict, audience: str, at: int) -> ParsedDelegation | None:
    if raw.get('kind') != 'delegation':
        return None
    record = raw.get('record')
    if not isinstance(record, dict):
        return None
    required = {'v', 'principal', 'agent', 'audience', 'scopes', 'nonce', 'issuedAt', 'expiresAt', 'sig'}
    if set(record) != required or record.get('v') != 1:
        return None
    if record['audience'] != audience:
        return None
    scopes = record.get('scopes')
    if not isinstance(scopes, list) or FORUM_READ_SCOPE not in scopes:
        return None
    issued = record['issuedAt']
    expires = record['expiresAt']
    if not isinstance(issued, int) or not isinstance(expires, int):
        return None
    if at < issued or at >= expires:
        return None
    principal = record['principal']
    if not verify_sea_signature(principal, record['sig'], agent_delegation_bytes(record)):
        return None
    return ParsedDelegation(record=record, delegation_id=delegation_id(record))


def _delegation_revoked(rows: list, wanted: str, owner: str, at: int) -> bool:
    for raw in rows:
        if raw.get('kind') != 'revocation':
            continue
        record = raw.get('record')
        if not isinstance(record, dict) or record.get('v') != 1:
            continue
        if record.get('delegationId') != wanted or record.get('principal') != owner:
            continue
        issued = record.get('issuedAt')
        if isinstance(issued, int) and issued <= at:
            if verify_sea_signature(owner, record.get('sig', ''), _revocation_bytes(record)):
                return True
    return False


def _revocation_bytes(record: dict) -> bytes:
    from hypermesh_service.squad_sociacl import lp_encode
    return lp_encode([
        'sociacl-agent-revocation-v1',
        '1',
        record['principal'],
        record['delegationId'],
        str(record['issuedAt']),
    ])


async def load_delegation(delegation_id_value: str, *, at: int | None = None) -> ParsedDelegation:
    if not DELEGATION_ID_RE.fullmatch(delegation_id_value):
        raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation id required'})
    origin, tenant, scope, api_key, audience = _acl_config()
    at = int(at if at is not None else time.time())
    url = f'{origin}/api/v1/acl/sociacl/delegations/{scope}/snapshot'
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            response = await client.post(
                url,
                json={'evaluatedAt': at},
                headers={
                    'X-Api-Key': api_key,
                    'X-Tenant-ID': tenant,
                    'Content-Type': 'application/json',
                },
            )
        if response.status_code != 200:
            raise SquadAclMisconfigured()
        payload: dict[str, Any] = response.json()
        snapshot = payload.get('snapshot')
        if not snapshot or snapshot.get('completeThrough') != at:
            raise SquadAclMisconfigured()
        if snapshot.get('audience') != audience:
            raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation audience differs'})
        rows = snapshot.get('rows') or []
        for raw in rows:
            parsed = _parse_delegation_row(raw, audience, at)
            if parsed and parsed.delegation_id == delegation_id_value:
                if _delegation_revoked(rows, parsed.delegation_id, parsed.record['principal'], at):
                    raise HTTPException(403, detail={'code': 'squad_delegation_revoked', 'detail': 'Delegation revoked'})
                return parsed
        raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation unavailable'})
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise SquadAclMisconfigured() from None


def verify_delegation_for_forum(parsed: ParsedDelegation, *, forum_id: str, agent: str) -> None:
    record = parsed.record
    if not record['nonce'].startswith(enrollment_nonce_prefix(forum_id)):
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum', 'detail': 'Delegation forum differs'})
    if record['agent'] != agent:
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_agent', 'detail': 'Delegation agent differs'})