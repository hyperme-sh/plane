"""Unit contract for the tenant-bound gateway run control."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
from sqlalchemy.sql.dml import Update

from hypermesh_service import gateway_control


async def test_replica_gateway_credentials_share_only_the_target_lease(monkeypatch):
    tenant, lease_id, other_lease = uuid4(), uuid4(), uuid4()
    states = {(tenant, lease_id): "running", (tenant, other_lease): "running"}

    @asynccontextmanager
    async def transaction(tenant_id):
        class Store:
            async def scalar(self, statement):
                params = statement.compile().params
                assert tenant_id in params.values()
                target = next(value for value in params.values() if value in (lease_id, other_lease))
                key = tenant_id, target
                if isinstance(statement, Update):
                    if key not in states or ("cancelled" in params.values() and
                            params["gateway_run_state"] in {"paused", "draining"} and
                            states[key] == "cancelled"):
                        return None
                    states[key] = params["gateway_run_state"]
                return states.get(key)

        yield Store()

    monkeypatch.setattr(gateway_control, "transaction", transaction)
    app = FastAPI()
    app.include_router(gateway_control.router, prefix="/api/v1")
    app.state.hm_store = SimpleNamespace(gateway_by_secret=lambda scope, secret: (
        SimpleNamespace(tenant_id=scope) if secret in {"hm_gw_first", "hm_gw_second"} else None
    ))
    path = "/api/v1/hypermesh/gateway/leases"
    first = {"X-Tenant-ID": str(tenant), "Authorization": "Bearer hm_gw_first"}
    second = first | {"Authorization": "Bearer hm_gw_second"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://plane.test",
    ) as client:
        target = f"{path}/{lease_id}/control"
        assert (await client.put(target, headers=first, json={"action": "pause"})).json() == {"state": "paused"}
        assert (await client.get(target, headers=second)).json() == {"state": "paused"}
        assert (await client.get(f"{path}/{other_lease}/control", headers=second)).json() == {"state": "running"}
        assert (await client.get(target, headers=second | {"X-Tenant-ID": str(uuid4())})).status_code == 404
        assert (await client.get(target, headers=second | {"Authorization": "Bearer invalid"})).status_code == 401
