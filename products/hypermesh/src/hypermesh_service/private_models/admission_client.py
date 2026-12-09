"""Versioned private-admission HTTP boundary; no cross-product implementation imports."""

import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException


@asynccontextmanager
async def admission_client(tenant_id):
    address = os.environ.get("HYPERMESH_MODEL_ADMISSION_URL", "")
    token = os.environ.get("HYPERMESH_MODEL_ADMISSION_TOKEN", "")
    parsed = urlsplit(address)
    if (
        len(token) < 32
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/")
        != "/api/v1/aiuditor/internal/private-model-admissions"
    ):
        raise HTTPException(503, "Private admission authority is unavailable")
    async with httpx.AsyncClient(
        headers={"X-Model-Admission-Token": token, "X-Tenant-ID": str(tenant_id)},
        timeout=20,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        try:
            yield AdmissionHTTP(client, address.rstrip("/"))
        except (httpx.HTTPError, ValueError):
            raise HTTPException(
                503, "Private admission authority is unavailable"
            ) from None


async def accepted(response):
    if response.status_code in (400, 404, 409, 410, 413, 422):
        raise HTTPException(409, "Private admission scope or evidence conflicts")
    if response.status_code < 200 or response.status_code >= 300:
        raise HTTPException(503, "Private admission authority is unavailable")
    data = response.json()
    if not isinstance(data, dict):
        raise HTTPException(503, "Private admission authority response is invalid")
    return data


class AdmissionHTTP:
    def __init__(self, client, address):
        self.client = client
        self.address = address

    async def post(self, path, *, json):
        return await self.client.post(self.address + ("/" + path if path else ""), json=json)

    async def get(self, path):
        return await self.client.get(self.address + "/" + path)
