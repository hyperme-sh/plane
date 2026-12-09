"""Existing operator authority manages peer inventory and explicit grants."""
from datetime import datetime
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from hypermesh_service.operator_auth import require_resolve_actor

router=APIRouter(prefix="/peers")


def owner(request):
    tenant=require_resolve_actor(request)
    inventory=getattr(request.app.state,"peer_inventory",None)
    if inventory is None:
        raise HTTPException(503,"Peer inventory is not configured")
    return tenant, inventory


@router.get("")
def inventory(request:Request):
    tenant, store=owner(request)
    return store.list(tenant)


class Grant(BaseModel):
    model_config=ConfigDict(extra="forbid")
    public_key:str=Field(min_length=44,max_length=44)
    capability:str
    expires_at:datetime


@router.post("/grants")
def grant(body:Grant,request:Request):
    tenant,store=owner(request)
    try:
        store.grant(tenant,body.public_key,body.capability,body.expires_at,"authenticated-plane-operator")
    except ValueError:
        raise HTTPException(422,"Peer grant refused") from None
    return {"granted":True}


class Revoke(BaseModel):
    model_config=ConfigDict(extra="forbid")
    public_key:str=Field(min_length=44,max_length=44)
    capability:str


@router.delete("/grants")
def revoke(body:Revoke,request:Request):
    from sqlalchemy import delete
    from hypermesh_service.peer_inventory import grants
    tenant,store=owner(request)
    with store.transaction(tenant) as (session,tid):
        session.execute(delete(grants).where(grants.c.tenant_id==tid,
            grants.c.public_key==body.public_key,grants.c.capability==body.capability))
    return {"revoked":True}
