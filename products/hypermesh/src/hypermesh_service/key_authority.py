"""Current User-owned authority and persistent key scope bindings.

Enabled by the deployment owner after schema qualification. No tenant-wide role
fallback, directory reads, synthetic sessions or authority caching in this mode.
"""
from dataclasses import dataclass, replace
from datetime import datetime, UTC
import json
import os
import re
import stat

import ssl
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException
import httpx

from controlplane_identity.security.tenant_session_jwt import ISSUER, SPANOPTICON_AUTH, is_smoke_session



@dataclass(frozen=True)
class Selection:
    tenant_id: uuid.UUID
    organization_id: uuid.UUID | None
    network_id: str
    scope_kind: str
    subject: str
    generation: str
    manifest_sha256: str
    org_admin: bool=False


def selected(claims,tenant_id,subject):
    try:
        if (not isinstance(claims,dict) or is_smoke_session(claims) or claims.get('iss')!=ISSUER
                or claims.get('spanopticon_auth')!=SPANOPTICON_AUTH
                or type(claims.get('scope_version')) is not int or claims['scope_version']!=1
                or claims.get('sub')!=subject or not subject or subject.startswith('apikey:')
                or uuid.UUID(claims['tenant_id'])!=tenant_id):raise ValueError()
        kind=claims['scope_kind'];org=claims.get('organization_id')
        if kind not in ('organization','network') or (kind=='organization')!=(org is not None):raise ValueError()
        network=claims['network_id'];generation=claims['scope_generation'];manifest=claims['scope_manifest_sha256']
        if (not isinstance(network,str) or not 1<=len(network)<=255
                or not isinstance(generation,str) or not 1<=len(generation)<=128
                or not isinstance(manifest,str) or not re.fullmatch('[a-f0-9]{64}',manifest)):raise ValueError()
        return Selection(tenant_id,uuid.UUID(org) if org is not None else None,network,kind,subject,generation,manifest)
    except (ValueError,TypeError,KeyError,AttributeError):
        raise HTTPException(403,'Current signed organization or network scope required') from None



def credential(variable="API_KEYS_AUTHORITY_TOKEN_FILE"):
    try:
        path=os.environ[variable]
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077 or info.st_uid not in (0,os.geteuid()):raise ValueError()
            with os.fdopen(fd,'r',closefd=False) as stream:secret=stream.read(65)
        finally:os.close(fd)
        if not re.fullmatch('[a-f0-9]{64}',secret):raise ValueError()
        return secret
    except (OSError,ValueError,KeyError,UnicodeError):
        raise HTTPException(503,'Key authority credential unavailable') from None


async def authorize(selection,operation,*,purpose=None,scopes=(),deployment_operation=None):
    base=os.environ.get('API_KEYS_USER_AUTHORITY_URL','').rstrip('/')
    parsed=urlsplit(base)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path):
        raise HTTPException(503,'Key authority URL unavailable')
    body=dict(version=1,request_id=str(uuid.uuid4()),subject=selection.subject,
        tenant_id=str(selection.tenant_id),network_id=selection.network_id,
        organization_id=str(selection.organization_id) if selection.organization_id else None,
        scope_kind=selection.scope_kind,generation=selection.generation,
        manifest_sha256=selection.manifest_sha256,operation=operation,purpose=purpose,scopes=list(scopes))
    if deployment_operation is not None:
        body['deployment_operation'] = deployment_operation
    try:
        context=ssl.create_default_context(cafile=os.environ.get('API_KEYS_USER_AUTHORITY_CA_FILE') or None)
        async with httpx.AsyncClient(timeout=3,trust_env=False,follow_redirects=False,verify=context) as client:
            async with client.stream('POST',base+'/api/v1/internal/key-authority',
                headers={'Authorization':'Bearer '+credential(),'X-Tenant-ID':str(selection.tenant_id)},json=body) as response:
                if response.status_code==403:raise HTTPException(403,'Current key authority refused')
                if response.status_code!=200 or 'no-store' not in response.headers.get('Cache-Control',''):
                    raise ValueError()
                raw=bytearray()
                async for part in response.aiter_bytes():
                    raw.extend(part)
                    if len(raw)>16*1024:raise ValueError()
                facts=json.loads(raw)
        if (not isinstance(facts,dict) or type(facts.get('version')) is not int or any(facts.get(k)!=v for k,v in body.items())
                or type(facts.get('allowed')) is not bool or type(facts.get('org_admin')) is not bool):raise ValueError()
        observed=datetime.fromisoformat(facts['observed_at'])
        if observed.tzinfo is None or abs((datetime.now(UTC)-observed).total_seconds())>30:raise ValueError()
        if not facts['allowed']:raise HTTPException(403,'Current key authority refused')
        return replace(selection,org_admin=facts['org_admin'])
    except HTTPException:raise
    except (OSError,httpx.HTTPError,ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(503,'Current key authority unavailable') from None


