"""Read financial obligations from their payment owner over HTTP."""
from hypermesh_service.payment_client import provider_base_url
import httpx
from fastapi import HTTPException
from controlplane_api.config import settings

async def read_obligations(tenant_id):
    url = provider_base_url()
    token = settings.payment_internal_token
    if not url or not token:
        raise HTTPException(503, 'Payment owner is not configured')
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        response = await client.get(url + '/api/v1/payments/internal/obligations',
            headers={'X-Tenant-ID':str(tenant_id),'X-Internal-Token':token})
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows,list):
            raise HTTPException(502,'Invalid payment owner response')
        return rows
