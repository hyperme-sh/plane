"""Atomic checkpoint and task-worker generation changes on the existing row."""
import base64
import hashlib
import json
from copy import deepcopy
from uuid import uuid4
from hypermesh_service import bot_assignment as bots, bot_coding as coding

def change(state,*,tenant_id,owner_id,run_id,revision,request_id,action,now):
    bots.owner(state,tenant_id=tenant_id,owner_id=owner_id)
    request_id=bots._id(request_id)
    if action not in ('restart','reassign','retire'):raise bots.Refused('Explicit worker action required')
    result=bots._copy(state,now);run=result.get('coding_runs',{}).get(run_id)
    if not run:raise bots.Refused('Selected task required')
    previous=run.get('handovers',{}).get(request_id)
    if previous:
        if previous['action']!=action or previous['requested_revision']!=revision:raise bots.Refused('Worker request changed')
        from hypermesh_service.bot_continue import view
        return result,dict(run=view(run),handoff=deepcopy(previous))
    if state.get('selected_coding_run')!=run_id or run['revision']!=revision:raise bots.Refused('Current selected task revision required')
    from hypermesh_service.bot_continue import refresh,view
    refresh(result,run,now)
    if run['current'] is not None:raise bots.Refused('Resolve queued, in-flight or uncertain chunk before changing worker')
    if action!='retire' and (run['stopped'] or run['state']=='completed'):raise bots.Refused('Ended task cannot restart')
    if action=='retire' and run.get('worker_id',run['id']) is None:raise bots.Refused('Task worker is already retired')
    if len(run.get('handovers',{}))>=16:raise bots.Refused('Worker history full')
    checkpoint=dict(goal=run['plan']['goal'],completion=run['plan']['completion'],workspace=run['workspace'],identity=deepcopy(run['identity']),results=deepcopy(run['results']),observations=deepcopy(run.get('observations')),tracking=deepcopy(run['plan'].get('tracking',[])),continue_enabled=run['continue_enabled'],state=run['state'],used_tokens=run['used_tokens'],used_chunks=run['used_chunks'],deadline=run['deadline'])
    encoded=json.dumps(checkpoint,sort_keys=True,separators=(',',':'),allow_nan=False)
    if len(encoded.encode())>16384:raise bots.Refused('Compact the task observations before handoff')
    old=run.get('worker_id',run['id']);new=None if action=='retire' else str(uuid4())
    handoff=dict(request_id=request_id,requested_revision=revision,action=action,old_worker=old,new_worker=new,generation=run.get('worker_generation',1)+1,checkpoint_sha256=hashlib.sha256(encoded.encode()).hexdigest(),checkpoint=checkpoint,at=now,unfinished=run['state']!='completed')
    # BotStore commits this checkpoint and generation together under its row lock.
    # A crash before commit publishes neither; a repeated request returns this
    # same transition instead of creating a second replacement.
    run.setdefault('handovers',{})[request_id]=handoff
    run['checkpoint']=checkpoint;run['worker_generation']=handoff['generation'];run['worker_id']=new
    if action=='retire' and run['state']!='completed':
        run['retired_state']=(run['state'],run['reason']);run.update(state='paused',reason='worker-retired')
    elif action!='retire' and run['reason']=='worker-retired':
        prior=run.pop('retired_state',('paused','pause'));run.update(state=prior[0],reason=prior[1])
    run['revision']+=1
    return result,dict(run=view(run),handoff=deepcopy(handoff))

def submission(run,chunk,state,identity):
    raw=chunk['submission_base64']
    if run.get('checkpoint'):
        body,_=coding.submission(raw,state,identity,chunk['id'])
        summary=json.dumps(run['checkpoint'],sort_keys=True,separators=(',',':'))
        body['prompt']='Task handoff. Preserve the declared scope; do not repeat completed work.\n'+summary+'\nNext declared acceptance unit:\n'+body['prompt']
        raw=base64.b64encode(json.dumps(body,separators=(',',':')).encode()).decode()
    body,_=coding.submission(raw,state,identity,chunk['id'])
    return raw,len(body['prompt'].encode())+body['max_output_tokens']
