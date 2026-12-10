"""Resolve the replica with the newest live handshake for an assigned tunnel."""

from time import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service.lab_hosts import transaction
from hypermesh_service.safety_flags import _require_gateway

router = APIRouter(prefix="/hypermesh/gateway/tunnels", tags=["gateway-control"])
MAX_HANDSHAKE_AGE = 180


class PeerOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replica: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    handshake_epoch: int = Field(gt=0, strict=True)
    peer_public_key: str = Field(pattern=r"^[A-Za-z0-9+/]{43}=$")


_ASSIGNMENT = """
    t.id = :tunnel AND t.tenant_id = :tenant AND t.assigned_gateway_id = :gateway
    AND t.status = 'allocated'
"""
_READ = text("""
    SELECT o.replica, o.handshake_epoch, o.peer_public_key
    FROM gateway_peer_owners o JOIN hypermesh_tunnels t
      ON t.id = o.tunnel_id AND t.tenant_id = o.tenant_id
      AND t.assigned_gateway_id = o.gateway_id AND t.peer_public_key = o.peer_public_key
    WHERE """ + _ASSIGNMENT + " AND o.handshake_epoch > :cutoff")

_REPORT = text("""
    INSERT INTO gateway_peer_owners (tenant_id, tunnel_id, gateway_id, peer_public_key, replica, handshake_epoch)
    SELECT t.tenant_id, t.id, t.assigned_gateway_id, t.peer_public_key, :replica, :epoch
    FROM hypermesh_tunnels t WHERE """ + _ASSIGNMENT + """ AND t.peer_public_key = :peer
    FOR SHARE OF t
    ON CONFLICT (tunnel_id) DO UPDATE
    SET gateway_id = EXCLUDED.gateway_id, peer_public_key = EXCLUDED.peer_public_key,
        replica = EXCLUDED.replica, handshake_epoch = EXCLUDED.handshake_epoch
    WHERE gateway_peer_owners.gateway_id <> EXCLUDED.gateway_id
       OR gateway_peer_owners.peer_public_key <> EXCLUDED.peer_public_key
       OR (gateway_peer_owners.handshake_epoch, gateway_peer_owners.replica)
           < (EXCLUDED.handshake_epoch, EXCLUDED.replica)
""")


@router.put("/{tunnel_id}/peer-owner", status_code=204)
async def report_owner(request: Request, tunnel_id: UUID, body: PeerOwner):
    gateway = _require_gateway(request)
    now = int(time())
    if not now - MAX_HANDSHAKE_AGE < body.handshake_epoch <= now:
        raise HTTPException(422, "Handshake timestamp is outside the active window")
    async with transaction(gateway.tenant_id) as session:
        await session.execute(_REPORT, {
            "tenant": gateway.tenant_id, "gateway": gateway.id, "tunnel": tunnel_id,
            "replica": body.replica, "epoch": body.handshake_epoch, "peer": body.peer_public_key,
        })
    return Response(status_code=204)


@router.get("/{tunnel_id}/peer-owner", response_model=PeerOwner)
async def read_owner(request: Request, response: Response, tunnel_id: UUID):
    gateway = _require_gateway(request)
    async with transaction(gateway.tenant_id) as session:
        result = await session.execute(_READ, {
            "tenant": gateway.tenant_id, "gateway": gateway.id, "tunnel": tunnel_id,
            "cutoff": int(time()) - MAX_HANDSHAKE_AGE,
        })
        row = result.mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "No live owner for the assigned peer")
    response.headers["Cache-Control"] = "no-store"
    return PeerOwner.model_validate(dict(row))
