"""Continue controls share the existing owner and enrolled-machine authorities."""
import time
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, StrictBool
from hypermesh_service import bot_continue as policy, bot_machine_routes as machines
from hypermesh_service.site_auth import bearer_secret

router=APIRouter()

class Start(machines.Context):
    run_id: UUID
    plan: dict
    continue_enabled: StrictBool = True

class Scope(machines.Context):
    workspace: str = Field(min_length=2,max_length=4096)

class Advance(Scope):
    run_id: UUID
    revision: int = Field(ge=1)
    chunk_id: UUID
    context: str | None = Field(default=None,max_length=16000)

class Record(Scope):
    run_id: UUID
    chunk_id: UUID
    outcome: Literal['passed','needs-input','external-blocker','limit','check-failed']
    feedback: str | None = Field(default=None,max_length=4000)
    workspace_sha256: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    output_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')

class Control(Scope):
    run_id: UUID
    revision: int = Field(ge=1)
    action: Literal['continue-on','continue-off','pause','stop','resume']

@router.post('/{bot_id}/continue-tasks')
async def start(bot_id:UUID,body:Start,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store'
    auth=await bots.owner(request)
    claims=bots._tenant_session_claims(bearer_secret(request))
    registered=await machines.registration(auth['tenant_id'],body.device_id)
    if not claims or claims.get('sub')!=registered['owner_sub']:raise HTTPException(403,'Registered host owner required')
    bound={**registered,'assignment_id':str(body.assignment_id),'session_id':str(body.session_id)}
    return await bots.change(request,bot_id,lambda state:policy.start(state,**auth,identity=bound,
        run_id=str(body.run_id),plan=body.plan,continue_enabled=body.continue_enabled,now=time.time()))

@router.post('/{bot_id}/continue-control')
async def control(bot_id:UUID,body:Control,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    def change(state):
        run=state.get('coding_runs',{}).get(str(body.run_id))
        if (not run or run['identity']['device_id']!=str(body.device_id)
                or run['identity']['assignment_id']!=str(body.assignment_id)
                or run['identity']['session_id']!=str(body.session_id)
                or run['workspace']!=body.workspace):raise policy.bots.Refused('Task scope differs')
        return policy.control(state,**auth,run_id=str(body.run_id),revision=body.revision,action=body.action,now=time.time())
    return await bots.change(request,bot_id,change)

@router.get('/{bot_id}/continue-tasks/{run_id}')
async def status(bot_id:UUID,run_id:UUID,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    def change(state):
        bots.policy.owner(state,**auth)
        updated=bots.policy._copy(state,time.time());run=updated.get('coding_runs',{}).get(str(run_id))
        if not run:raise bots.policy.Refused('Task unavailable')
        policy.refresh(updated,run,time.time())
        return updated,dict(run=policy.view(run))
    return await bots.change(request,bot_id,change)

@router.post('/{bot_id}/machine/continue-state')
async def snapshot(bot_id:UUID,body:Scope,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';bound=await machines.identity(request,body)
    return await bots.change(request,bot_id,lambda state:policy.snapshot(state,identity=bound,project=body.workspace,now=time.time()))

@router.post('/{bot_id}/machine/continue-advance')
async def advance(bot_id:UUID,body:Advance,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';bound=await machines.identity(request,body)
    return await bots.change(request,bot_id,lambda state:policy.advance(state,identity=bound,project=body.workspace,
        run_id=str(body.run_id),revision=body.revision,chunk_id=str(body.chunk_id),context=body.context,now=time.time()))

@router.post('/{bot_id}/machine/continue-record')
async def record(bot_id:UUID,body:Record,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';bound=await machines.identity(request,body)
    return await bots.change(request,bot_id,lambda state:policy.record(state,identity=bound,project=body.workspace,
        run_id=str(body.run_id),chunk_id=str(body.chunk_id),outcome=body.outcome,output_sha256=body.output_sha256,feedback=body.feedback,workspace_sha256=body.workspace_sha256,now=time.time()))


@router.post('/{bot_id}/continue-selected')
async def selected(bot_id:UUID,body:Scope,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    claims=bots._tenant_session_claims(bearer_secret(request))
    registered=await machines.registration(auth['tenant_id'],body.device_id)
    if not claims or claims.get('sub')!=registered['owner_sub']:raise HTTPException(403,'Registered host owner required')
    bound={**registered,'assignment_id':str(body.assignment_id),'session_id':str(body.session_id)}
    def change(state):
        bots.policy.owner(state,**auth)
        return policy.snapshot(state,identity=bound,project=body.workspace,now=time.time())
    return await bots.change(request,bot_id,change)

class ProjectSettings(Scope):
    run_id: UUID
    revision: int = Field(ge=1)
    settings: dict

@router.post('/{bot_id}/continue-project')
async def project_settings(bot_id:UUID,body:ProjectSettings,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots, bot_project_plan
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    def change(state):
        run=state.get('coding_runs',{}).get(str(body.run_id))
        if not run or any(run['identity'][k]!=str(getattr(body,k)) for k in ('device_id','assignment_id','session_id')) or run['workspace']!=body.workspace:raise policy.bots.Refused('Task scope differs')
        return bot_project_plan.change(state,**auth,run_id=str(body.run_id),revision=body.revision,value=body.settings,now=time.time())
    return await bots.change(request,bot_id,change)

class Observations(Scope):
    run_id: UUID
    revision: int = Field(ge=1)
    observations: dict

@router.post('/{bot_id}/continue-observations')
async def observations(bot_id:UUID,body:Observations,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots, bot_advice
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    def change(state):
        run=state.get('coding_runs',{}).get(str(body.run_id))
        if not run or any(run['identity'][k]!=str(getattr(body,k)) for k in ('device_id','assignment_id','session_id')) or run['workspace']!=body.workspace:raise policy.bots.Refused('Task scope differs')
        return bot_advice.update(state,**auth,run_id=str(body.run_id),revision=body.revision,observations=body.observations,now=time.time())
    return await bots.change(request,bot_id,change)

class Handoff(Scope):
    run_id: UUID
    revision: int = Field(ge=1)
    action: Literal['restart','reassign','retire']

@router.post('/{bot_id}/continue-handoff')
async def handoff(bot_id:UUID,body:Handoff,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots, bot_handoff
    response.headers['Cache-Control']='no-store';auth=await bots.owner(request)
    def change(state):
        run=state.get('coding_runs',{}).get(str(body.run_id))
        if not run or any(run['identity'][k]!=str(getattr(body,k)) for k in ('device_id','assignment_id','session_id')) or run['workspace']!=body.workspace:raise policy.bots.Refused('Task scope differs')
        return bot_handoff.change(state,**auth,run_id=str(body.run_id),revision=body.revision,request_id=str(body.request_id),action=body.action,now=time.time())
    return await bots.change(request,bot_id,change)


class Money(machines.Operation):
    attempt_id: UUID
    currency: str = Field(pattern=r'^[A-Z]{3}$')
    maximum_micros: int = Field(strict=True, ge=0, le=1_000_000_000_000)
    price_source: str = Field(min_length=1, max_length=512)

@router.post('/{bot_id}/machine/continue-money')
async def money(bot_id:UUID,body:Money,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots, bot_money
    response.headers['Cache-Control']='no-store';bound=await machines.identity(request,body)
    return await bots.change(request,bot_id,lambda state:bot_money.reserve(state,identity=bound,
        task_id=str(body.task_id),operation_id=str(body.operation_id),request_sha256=body.request_sha256,
        attempt_id=str(body.attempt_id),currency=body.currency,maximum_micros=body.maximum_micros,
        price_source=body.price_source,now=time.time()))

class Work(Scope):
    run_id: UUID
    task_id: UUID
    generation: int = Field(strict=True,ge=1,le=17)
    action_id: UUID
    digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    phase: Literal['begin','check','complete']

@router.post('/{bot_id}/machine/continue-work')
async def work(bot_id:UUID,body:Work,request:Request,response:Response):
    from hypermesh_service import bot_routes as bots, bot_repair
    response.headers['Cache-Control']='no-store';bound=await machines.identity(request,body)
    return await bots.change(request,bot_id,lambda state:bot_repair.work(state,identity=bound,
        project=body.workspace,run_id=str(body.run_id),task_id=str(body.task_id),generation=body.generation,
        action_id=str(body.action_id),digest=body.digest,phase=body.phase,now=time.time()))
