"""Read agent delegations from the ACL service snapshot API."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import time
from typing import Any
from uuid import UUID

import httpx
from controlplane_identity.security.service_tokens import configured_client
from fastapi import HTTPException

from hypermesh_service.squad_sociacl import (
    DELEGATION_ID_RE, SEA_PUB_RE,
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


def _journal(forum_id: str) -> tuple[str, str | None]:
    """Invert StatementInit.initial_document's forum ID and match the browser journal."""
    if not forum_id.startswith('forum_'):
        # Older named forums have no embedded SEA key. Never use their setting
        # for a minted forum or to retry a failed per-Squad lookup.
        legacy = os.environ.get('SQUAD_ACL_SCOPE', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', legacy) or legacy.startswith('squad_'):
            raise SquadAclMisconfigured()
        return legacy, None
    match = re.fullmatch(r'forum_p_([0-9a-f]{192})_([0-9a-f]{32})', forum_id)
    if not match:
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum', 'detail': 'Invalid Squad forum'})
    coordinates = base64.urlsafe_b64encode(bytes.fromhex(match[1])).decode('ascii')
    owner = coordinates[:64] + '.' + coordinates[64:]
    digest = hashlib.sha256(owner.encode('ascii')).hexdigest()
    return f'squad_{digest}_{match[2]}', owner


def _acl_config() -> tuple[str, str, str]:
    origin = os.environ.get('SQUAD_ACL_ORIGIN', '').rstrip('/')
    tenant = os.environ.get('SQUAD_ACL_TENANT', '')
    audience = os.environ.get('SQUAD_S3RCH_ORIGIN', '').rstrip('/')
    if not all([origin.startswith('https://'), tenant, audience.startswith('https://')]):
        raise SquadAclMisconfigured()
    try:
        UUID(tenant)
    except ValueError:
        raise SquadAclMisconfigured() from None
    return origin, tenant, audience


def _parse_delegation_row(raw: dict, audience: str, at: int, signer: str | None = None) -> ParsedDelegation | None:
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
    if not verify_sea_signature(signer or principal, record['sig'], agent_delegation_bytes(record)):
        return None
    return ParsedDelegation(record=record, delegation_id=delegation_id(record))


def _delegation_revoked(rows: list, wanted: str, owner: str, at: int, signer: str | None = None) -> bool:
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
            if verify_sea_signature(signer or owner, record.get('sig', ''), _revocation_bytes(record)):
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


async def load_delegation(delegation_id_value: str, *, forum_id: str, at: int | None = None) -> ParsedDelegation:
    if not DELEGATION_ID_RE.fullmatch(delegation_id_value):
        raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation id required'})
    scope, owner = _journal(forum_id)
    origin, tenant, audience = _acl_config()
    at = int(at if at is not None else time.time())
    url = (f'{origin}/api/v1/acl/sociacl/delegations/{scope}/snapshot' if owner is None
           else f'{origin}/internal/plane/{scope}/snapshot')
    selector = {'evaluatedAt': at} if owner is None else {'forum': forum_id, 'delegationId': delegation_id_value}
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            if owner is None:
                key = os.environ.get('SQUAD_ACL_API_KEY', '')
                if not key:
                    raise SquadAclMisconfigured()
                response = await client.post(
                    url, json=selector,
                    headers={'X-Api-Key': key, 'X-Tenant-ID': tenant, 'Content-Type': 'application/json'},
                )
            else:
                async def send(token, request_id):
                    return await client.post(
                        url, json=selector,
                        headers={"Authorization": "Bearer " + token, "X-Tenant-ID": tenant,
                                 "Content-Type": "application/json"},
                    )

                response = await service_client().request(
                    audience="acl", scopes=frozenset({"acl.squad.lookup"}),
                    request_id=delegation_id_value, deadline=asyncio.get_running_loop().time() + 5,
                    send=send,
                )
        if owner is not None and response.status_code == 403:
            raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation unavailable'})
        if response.status_code != 200:
            raise SquadAclMisconfigured()
        payload: dict[str, Any] = response.json()
        snapshot = payload.get('snapshot')
        return _lookup_snapshot(snapshot, audience, at, owner, delegation_id_value)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise SquadAclMisconfigured() from None


def _lookup_snapshot(snapshot, audience, at, owner, delegation_id_value):
    # Named journals echo evaluatedAt. Minted lookups use ACL's own second.
    through = snapshot.get('completeThrough') if isinstance(snapshot, dict) else None
    tolerance = 1 if owner is not None else 0
    if type(through) is not int or abs(through - at) > tolerance:
        raise SquadAclMisconfigured()
    if snapshot.get('audience') != audience:
        raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation audience differs'})
    at = max(at, through)
    signer = snapshot.get('currentKey') if owner is not None else None
    if owner is not None and (not isinstance(signer, str) or not SEA_PUB_RE.fullmatch(signer)):
        raise SquadAclMisconfigured()
    rows = snapshot.get('rows') or []
    for raw in rows:
        parsed = _parse_delegation_row(raw, audience, at, signer)
        if parsed and parsed.delegation_id == delegation_id_value:
            if owner is not None and parsed.record['principal'] != owner:
                raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum',
                                                 'detail': 'Delegation owner differs'})
            if _delegation_revoked(rows, parsed.delegation_id, parsed.record['principal'], at, signer):
                raise HTTPException(403, detail={'code': 'squad_delegation_revoked', 'detail': 'Delegation revoked'})
            return parsed
    raise HTTPException(403, detail={'code': 'squad_delegation_missing', 'detail': 'Delegation unavailable'})


def verify_delegation_for_forum(parsed: ParsedDelegation, *, forum_id: str, agent: str) -> None:
    record = parsed.record
    if not record['nonce'].startswith(enrollment_nonce_prefix(forum_id)):
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum', 'detail': 'Delegation forum differs'})
    if record['agent'] != agent:
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_agent', 'detail': 'Delegation agent differs'})


def service_client():
    return configured_client("svc-plane", "PLANE_PRIVATE_KEY")
