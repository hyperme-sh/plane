"""Owner-selected Gateway drain handshake before digest close claims."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import httpx
from fastapi import HTTPException
from hypermesh_service.meter_forwarding import enabled_lease


def selection(lease):
    if lease is None or not enabled_lease(lease):
        return []
    return [m for m in lease.creation_intent['meter_terms']['meters']
            if m in {'token_digest_count', 'prompt_digest_count'}]


def bound_intent(lease, gateway):
    intent = dict(lease.creation_intent or {})
    if enabled_lease(lease):
        original = intent.get('meter_gateway_id')
        if original is not None and original != str(gateway):
            raise HTTPException(409, 'Original digest Gateway must drain before reassignment')
        intent['meter_gateway_id'] = str(gateway)
    return intent


async def drain(store, lease):
    if not enabled_lease(lease) or lease.activated_at is None:
        return
    tunnels = [t for t in store.tunnels_for(lease.tenant_id).values() if t.lease_id == lease.id]
    original = (lease.creation_intent or {}).get('meter_gateway_id')
    gateways = {original} if original else {str(t.assigned_gateway_id) for t in tunnels if t.assigned_gateway_id is not None}
    if len(gateways) != 1:
        raise HTTPException(503, 'Original digest Gateway assignment required')
    gateway = next(iter(gateways))
    try:
        config = json.loads(os.environ.get('HYPERMESH_METER_GATEWAYS_JSON', '{}'))[gateway]
        base = config['url'].rstrip('/')
        parsed = urlsplit(base)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('Invalid Gateway URL')
        secret = Path(config['token_file']).read_text().strip()
        if not secret or any(c.isspace() for c in secret):
            raise ValueError('Invalid Gateway credential')
        async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
            response = await client.post(f'{base}/api/v1/hypermesh-gateway/leases/{lease.id}/meter-drain',
                headers={'Authorization':f'Bearer {secret}', 'X-Tenant-ID':str(lease.tenant_id)})
        expected = {'tenant_id':str(lease.tenant_id), 'lease_id':str(lease.id), 'gateway_id':gateway, 'drained':True}
        if response.status_code != 200 or response.json() != expected:
            raise ValueError('Gateway counts are not drained')
    except (KeyError, TypeError, ValueError, OSError, httpx.HTTPError) as exc:
        raise HTTPException(503, 'Gateway count requests must drain before close') from exc
