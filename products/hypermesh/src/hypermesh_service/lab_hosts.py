"""Explicit, audited lab designation for an existing idle enrolled host."""
import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import uuid

from controlplane_identity.security.tenant_session_jwt import is_smoke_session
from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.lease_auth import _tenant_session_claims
from hypermesh_service.lease_operator_authority import require_current_network_operator
from hypermesh_service.models import (
    HypermeshDevice, HypermeshDeviceHealth, HypermeshJob, HypermeshLease,
    HypermeshLabHostDesignation, HypermeshModelValidation, HypermeshOnboardingRun,
)
from hypermesh_service.recertification import certification_current
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

from hypermesh_service.domain.models import placement_blocked

router=APIRouter(prefix='/hypermesh/host-certification',tags=['host-certification'])


class LabDesignation(BaseModel):
    model_config=ConfigDict(extra='forbid')
    request_id: uuid.UUID
    expected_lab: StrictBool
    lab: StrictBool
    reason: str=Field(min_length=3,max_length=120)


@asynccontextmanager
async def transaction(tenant):
    async with get_session_maker()() as session:
        try:
            await set_current_tenant_id_guc(session,tenant)
            yield session
            await session.commit()
        except SQLAlchemyError:
            await session.rollback()
            raise HTTPException(503,'Lab designation state unavailable') from None
        except BaseException:
            await session.rollback()
            raise


def configured_network():
    network=os.environ.get('HYPERMESH_NETWORK_ID','hyperme.sh').strip()
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,253}',network):
        raise HTTPException(503,'Configured Hypermesh network is unavailable')
    return network


def network_admin(request):
    token=bearer_secret(request)
    claims=_tenant_session_claims(token) if token else None
    methods=claims.get('amr') if claims else None
    realm=claims.get('realm_access') if claims else None
    roles=realm.get('roles') if isinstance(realm,dict) else None
    if (not claims or claims.get('azp')!='controlplane-frontend' or claims.get('scope_kind')!='network' or claims.get('scope_version')!=1
            or claims.get('organization_id') is not None or claims.get('network_id')!=configured_network()
            or not isinstance(roles,list) or 'network:admin' not in roles or is_smoke_session(claims)
            or claims.get('account_type') in ('service','machine')
            or not isinstance(methods,list) or not any(isinstance(m,str) and m in {'pwd','otp','mfa','webauthn','hwk'} for m in methods)
            or not isinstance(claims.get('sub'),str) or not 1<=len(claims['sub'])<=512):
        raise HTTPException(403,'Interactive network administrator required')
    tenant=require_tenant_id(request)
    if str(tenant)!=str(claims.get('tenant_id')):raise HTTPException(403,'Session tenant differs')
    return tenant,claims['sub']


def idle_host(device, desired, health=None, *, allow_warm=False, managed_fixture=False):
    cold = device.loaded_instance_state == 'none' and device.loaded_catalog_id is None
    warm = allow_warm and device.loaded_instance_state == 'green' and bool(device.loaded_catalog_id)
    if (not device.enrolled or device.archived_at is not None or device.sell_state not in (('selling', 'n/a') if managed_fixture else ('selling','paused'))
            or placement_blocked(device) or device.role!='host' or device.host_type!='model'
            or not (cold or warm)):
        raise HTTPException(409,'Lab designation requires an idle enrolled model host')
    if desired and (device.path_b_state!='green' or not certification_current(device)):
        if managed_fixture and device.class_id not in ("agx-large", "nx-volume"):
            from datetime import timedelta
            if (not health or not timedelta(0) <= datetime.now(UTC) - health.received_at < timedelta(minutes=3)
                    or not device.observed_environment_hash or not device.hardware_shape_signature
                    or (device.path_a or {}).get("intake_result") != "accepted"):
                raise HTTPException(409, "Managed lab requires accepted intake and fresh hardware health")
        else:
            require_sustained_bootstrap(device, health)


def require_sustained_bootstrap(device, health):
    from hypermesh_service.sustained_certification import capable_health
    if (not isinstance(device.path_a, dict) or device.path_a.get('intake_result') != 'accepted'
            or not device.observed_environment_hash or not capable_health(device, health)):
        raise HTTPException(409,'Fresh certification or accepted sustained-capable host required before lab designation')


async def change(session,tenant,device_id,body,subject, *, required_protocol=None, expected_class_id=None, managed_fixture=False):
    if required_protocol not in (None, "sustained-decode-v2") or (required_protocol and not body.lab):
        raise ValueError("Invalid lab bootstrap protocol")
    # Lease placement, private validation and native onboarding lock this same
    # device. Serialize those writers without blocking foreign-key checks
    # from fleet alerts. Designation does not change the device key.
    device=await session.scalar(select(HypermeshDevice).where(
        HypermeshDevice.tenant_id==tenant,HypermeshDevice.id==device_id).with_for_update(key_share=True))
    if device is None:raise HTTPException(404,'Device not found')
    if expected_class_id is not None and device.class_id != expected_class_id:
        raise HTTPException(409, 'Declared lab hardware class differs')
    if managed_fixture:
        from hypermesh_service import managed_lab_fixture as fixture
        if (not fixture.matches(device) or not device.enroll_token_used_hash or not device.device_secret_hash
                or not device.wg_public_key or not body.lab or subject != fixture.ACTOR
                or body.request_id != fixture.request_id(device) or device.reboot_required):
            raise HTTPException(409, "Managed lab scope unavailable")
        if await session.scalar(select(HypermeshLabHostDesignation.id).where(
                HypermeshLabHostDesignation.tenant_id == tenant,
                HypermeshLabHostDesignation.device_id == device_id).limit(1)):
            raise HTTPException(409, "Lab designation was superseded")
        if device.class_id in ("agx-large", "nx-volume"):
            required_protocol = "sustained-decode-v2"
    existing=await session.scalar(select(HypermeshLabHostDesignation).where(
        HypermeshLabHostDesignation.tenant_id==tenant,HypermeshLabHostDesignation.id==body.request_id))
    if existing is not None:
        if (existing.device_id!=device_id or existing.actor_subject!=subject or existing.previous_lab!=body.expected_lab
                or existing.lab!=body.lab or existing.reason!=body.reason):
            raise HTTPException(409,'Lab designation request binds different facts')
        latest=await session.scalar(select(HypermeshLabHostDesignation.id).where(
            HypermeshLabHostDesignation.tenant_id==tenant,HypermeshLabHostDesignation.device_id==device_id
        ).order_by(HypermeshLabHostDesignation.sequence.desc()).limit(1))
        if device.lab!=body.lab or latest!=body.request_id:raise HTTPException(409,'Lab designation was superseded')
        return {'request_id':body.request_id,'device_id':device_id,'lab':device.lab,'changed':False,'actor_subject':subject}
    if device.lab!=body.expected_lab or body.lab==body.expected_lab:
        raise HTTPException(409,'Lab designation precondition differs')
    health = None
    needs_certification = body.lab and (device.path_b_state != 'green' or not certification_current(device))
    if needs_certification:
        health = await session.scalar(select(HypermeshDeviceHealth).where(
            HypermeshDeviceHealth.tenant_id == tenant, HypermeshDeviceHealth.device_id == device_id))
    # A healthy preloaded model can be idle. The locked work checks below
    # still have to pass before an automatic TEST declaration may set lab.
    idle_host(device, body.lab, health, allow_warm=bool(required_protocol and not needs_certification), managed_fixture=managed_fixture)
    if (required_protocol or managed_fixture) and (device.admin_selling_hold or device.leaser_selling_hold):
        raise HTTPException(409, "Declared lab bootstrap waits for selling holds")
    queries=(
        select(HypermeshJob.id).where(HypermeshJob.tenant_id==tenant,HypermeshJob.device_id==device_id,HypermeshJob.status=='pending'),
        select(HypermeshLease.id).where(HypermeshLease.tenant_id==tenant,HypermeshLease.device_id==device_id,
            HypermeshLease.status.notin_(('ended','failed','refunded'))),
        select(HypermeshModelValidation.id).where(HypermeshModelValidation.tenant_id==tenant,HypermeshModelValidation.lab_device_id==device_id,
            HypermeshModelValidation.state=='planned',HypermeshModelValidation.expires_at>func.now()),
        select(HypermeshOnboardingRun.id).where(HypermeshOnboardingRun.tenant_id==tenant,HypermeshOnboardingRun.device_id==device_id,
            HypermeshOnboardingRun.state=='planned',HypermeshOnboardingRun.expires_at>func.now()),
    )
    for query in queries:
        if await session.scalar(query.limit(1)) is not None:raise HTTPException(409,'Reconcile host work before changing lab designation')
    session.add(HypermeshLabHostDesignation(id=body.request_id,tenant_id=tenant,device_id=device_id,
        previous_lab=device.lab,lab=body.lab,actor_subject=subject,reason=body.reason,created_at=datetime.now(UTC)))
    if required_protocol or (needs_certification and not managed_fixture):
        device.required_certification_protocol = "sustained-decode-v2"
    device.lab=body.lab
    await session.flush()
    return {'request_id':body.request_id,'device_id':device_id,'lab':device.lab,'changed':True,'actor_subject':subject}


@router.put('/devices/{device_id}/lab')
async def designate_lab(request:Request,device_id:uuid.UUID,body:LabDesignation,response:Response):
    tenant,subject=await asyncio.to_thread(network_admin,request)
    # Recheck current User authority for every write and identical retry. Roles
    # on a stale JWT, an org admin, internal token or service exchange do not suffice.
    await require_current_network_operator(request,tenant,subject,network=configured_network())
    async with transaction(tenant) as session:
        result=await change(session,tenant,device_id,body,subject)
    response.headers['Cache-Control']='no-store'
    return result
