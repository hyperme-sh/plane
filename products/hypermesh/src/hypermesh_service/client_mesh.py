"""Owner-authorized phone bootstrap through AIuditor and Gateway."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import time
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
import httpx
from pydantic import BaseModel, ConfigDict, Field

from hypermesh_service import client_machines as clients

router = APIRouter(prefix="/hypermesh/client-machines", tags=["client-machines"])


class MeshBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: uuid.UUID
    request_id: uuid.UUID
    access_token: str = Field(pattern=r"^hm_msi_[0-9a-f-]{36}\.[A-Za-z0-9_-]{43}$", repr=False)


def configuration():
    try:
        config = json.loads(os.environ.get("HYPERMESH_PHONE_GATEWAY", "{}"))
        origin = httpx.URL(config["origin"])
        if (origin.scheme != "https" or not origin.host or origin.username or origin.password
                or origin.query or origin.fragment or origin.path not in ("", "/")
                or not isinstance(config["token"], str) or len(config["token"]) < 32
                or not isinstance(config["gateway_id"], str) or not config["gateway_id"]):
            raise ValueError()
        return config
    except (ValueError, KeyError, TypeError):
        raise HTTPException(503, "Phone mesh provisioning is not configured") from None


async def gateway(config, state, operation, body):
    headers = {"X-Control-Plane-ID": state["control_plane_id"],
               "X-Phone-Plane-Token": config["token"], "X-Tenant-ID": state["tenant_id"]}
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", config["origin"].rstrip("/") +
                                     "/api/v1/hypermesh-gateway/phone-peers" + operation,
                                     headers=headers, json=body) as response:
                if response.status_code != 200:
                    raise ValueError()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 16384:
                        raise ValueError()
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Phone gateway unavailable") from None


async def current(who, body):
    tid = uuid.UUID(who["tenant_id"])
    async with clients.transaction(tid) as session:
        state = await clients.load(session, tid, body.device_id, lock=False)
        if (any(state[k] != who[k] for k in ("owner_id", "owner_sub", "tenant_id"))
                or state["request_id"] != str(body.request_id) or state["status"] != "bound"):
            raise HTTPException(403, "Current owned phone enrollment required")
        await clients.current_owner(session, state)
        return state


async def retire(state):
    """Best-effort immediate removal after local enrollment is revoked."""
    try:
        config = configuration()
        await gateway(config, state, "/remove", {key: state[key] for key in
                                                ("tenant_id", "device_id", "request_id")})
        return True
    except HTTPException:
        # A missing or unreachable gateway cannot roll back local revocation.
        # Existing kernel permission expires within the original grant bound.
        return False


def public_peer(peer, expected):
    try:
        if not isinstance(peer, dict) or any(peer.get(k) != v for k, v in expected.items()):
            raise ValueError()
        origin = httpx.URL(peer["conductor_origin"])
        address = ipaddress.IPv4Interface(peer["address"])
        destination = ipaddress.IPv4Address(origin.host)
        endpoint = httpx.URL("udp://" + peer["endpoint"])
        clients.Enrollment.canonical_key(peer["server_public_key"])
        if (origin.scheme != "https" or origin.username or origin.password or origin.query or origin.fragment
                or origin.path not in ("", "/") or not destination.is_private
                or address.network.prefixlen != 32 or not address.ip.is_private
                or peer["allowed_ips"] != [str(destination) + "/32"]
                or not endpoint.host or endpoint.port is None or endpoint.username or endpoint.password
                or endpoint.query or endpoint.fragment or endpoint.path not in ("", "/")
                or peer["expires_at"] <= time.time()):
            raise ValueError()
        return {key: peer[key] for key in (*expected.keys(), "address", "server_public_key",
                                          "endpoint", "allowed_ips", "conductor_origin")}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(503, "Phone gateway configuration invalid") from None


@router.post("/mesh")
async def provision(request: Request, body: MeshBody, response: Response):
    clients.private(response)
    who = await clients.owner(request)
    if not body.access_token.startswith("hm_msi_" + str(body.device_id) + "."):
        raise HTTPException(403, "Phone credential device differs")
    config = configuration()
    async with clients.proof_budget(request, uuid.UUID(who["tenant_id"])):
        state = await current(who, body)
        payload = {"device_id": str(body.device_id), "request_id": str(body.request_id),
                   "digest": hashlib.sha256(body.access_token.encode()).hexdigest(),
                   "wg_public_key": state["wg_public_key"], "gateway_id": config["gateway_id"]}
        result = await clients.authority(uuid.UUID(state["tenant_id"]), "client-mesh-grant", payload,
                                         authority_id=state["authority_id"])
        if (not isinstance(result, dict) or result.get("gateway_id") != config["gateway_id"]
                or not isinstance(result.get("grant"), str)
                or type(result.get("expires_at")) is not int
                or not time.time() < result["expires_at"] <= time.time() + 60):
            raise HTTPException(503, "Phone authorization unavailable")
        # A local revoke/owner change while obtaining the grant must win.
        fresh = await current(who, body)
        if any(fresh[k] != state[k] for k in ("wg_public_key", "authority_id", "control_plane_id")):
            raise HTTPException(403, "Phone authority changed")
        identity = {"tenant_id": state["tenant_id"], "device_id": str(body.device_id),
                    "request_id": str(body.request_id)}
        try:
            peer = await gateway(config, state, "", {**identity, "grant": result["grant"]})
            expected = {**identity, "gateway_id": config["gateway_id"],
                        "wg_public_key": state["wg_public_key"], "expires_at": result["expires_at"]}
            public = public_peer(peer, expected)
            await current(who, body)
            if public["expires_at"] <= time.time():
                raise HTTPException(503, "Phone authorization expired during owner check")
            # Explicit public fields only: never pass through a server capability.
            return public
        except BaseException:
            try:
                await gateway(config, state, "/remove", {**identity, "grant": result["grant"]})
            except Exception:
                # The kernel deadline remains the bound when cleanup is unreachable.
                pass
            raise
