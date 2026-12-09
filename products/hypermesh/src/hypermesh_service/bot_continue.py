"""Durable bounded Continue state on the existing bot row, with no new queue."""
from copy import deepcopy
import hashlib
import json
import re
from hypermesh_service import bot_assignment as bots, bot_machine as machine, bot_coding as coding

STATES = ('running','completed','needs-input','external-blocker','limit','paused')


def bounded_text(value, limit):
    if not isinstance(value,str) or not 1 <= len(value) <= limit:
        raise bots.Refused('Bounded task text required')
    return value


def start(state, *, tenant_id, owner_id, identity, run_id, plan, now, continue_enabled=True):
    bots.owner(state,tenant_id=tenant_id,owner_id=owner_id)
    machine.context(state,**identity,now=now)
    if type(continue_enabled) is not bool or 'coding' not in state['capabilities']:raise bots.Refused('Coding capability and explicit Continue choice required')
    run_id=bots._id(run_id)
    if run_id=='00000000-0000-0000-0000-000000000000':raise bots.Refused('Nonzero task ID required')
    if not isinstance(plan,dict) or set(plan)-{'tracking','project','execution'}!={'version','workspace','goal','completion','chunks','budgets'} or type(plan['version']) is not int or plan['version']!=1:
        raise bots.Refused('Versioned task plan required')
    coding.workspace(plan['workspace']);bounded_text(plan['goal'],4096);bounded_text(plan['completion'],4096)
    tracking=plan.get('tracking',[])
    if not isinstance(tracking,list) or len(tracking)>12 or any(not isinstance(url,str) or len(url)>512 or not re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull|actions/runs)/[0-9]+',url) for url in tracking):
        raise bots.Refused('Bounded central issue, PR and check links required')
    chunks,budget=plan['chunks'],plan['budgets']
    if not isinstance(chunks,list) or not 1<=len(chunks)<=16 or not isinstance(budget,dict) or set(budget)-{'money'}!={'seconds','tokens','chunks'}:
        raise bots.Refused('Bounded chunks and budgets required')
    for key,maximum in [('seconds',3600),('tokens',1048576),('chunks',16)]:
        if type(budget[key]) is not int or not 1<=budget[key]<=maximum:raise bots.Refused('Invalid task budget')
    if 'money' in budget:
        from hypermesh_service.bot_money import validate
        validate(budget['money'])
    if 'execution' in plan:
        from hypermesh_service.bot_repair import validate as validate_execution
        validate_execution(plan['execution'])
        if 'money' not in budget:raise bots.Refused('Edit tasks require a monetary cap')
    seen=set();tokens={};operations=set()
    for chunk in chunks:
        if not isinstance(chunk,dict) or set(chunk)!={'id','depends_on','completion','submission_base64'}:
            raise bots.Refused('Declared chunk contract required')
        cid=bots._id(chunk['id']);deps=chunk['depends_on'];bounded_text(chunk['completion'],2048)
        if cid!=chunk['id'] or cid=='00000000-0000-0000-0000-000000000000' or cid in seen or not isinstance(deps,list) or len(deps)>16 or any(not isinstance(d,str) for d in deps) or len(set(deps))!=len(deps) or any(d not in seen for d in deps):
            raise bots.Refused('Unique topologically ordered chunks required')
        body,_=coding.submission(chunk['submission_base64'],state,identity,cid)
        if body['operation_id'] in operations:raise bots.Refused('Unique chunk operations required')
        operations.add(body['operation_id']);seen.add(cid)
        # UTF-8 bytes conservatively reserve prompt tokens plus bounded output.
        tokens[cid]=len(body['prompt'].encode())+body['max_output_tokens']
    if "project" in plan:
        from hypermesh_service import bot_project_plan
        bot_project_plan.validate(plan["project"],chunks,identity["assignment_id"])
    raw=json.dumps(plan,sort_keys=True,separators=(',',':'),allow_nan=False)
    if len(raw.encode())>524288:raise bots.Refused('Task plan too large')
    digest=hashlib.sha256((raw+str(continue_enabled)).encode()).hexdigest()
    previous=state.get('coding_runs',{}).get(run_id)
    if previous:
        if previous['digest']!=digest or previous['identity']!=identity:raise bots.Refused('Task ID content changed')
        return deepcopy(state),view(previous)
    if any(cid in state['tasks'] for cid in seen):raise bots.Refused('Chunk IDs already used')
    selected=state.get('coding_runs',{}).get(state.get('selected_coding_run'))
    if selected and selected['state']!='completed' and not selected.get('stopped'):
        raise bots.Refused('Finish or explicitly stop the selected task first')
    if len(state.get('coding_runs',{}))>=32:raise bots.Refused('Task history full')
    result=bots._copy(state,now)
    run=dict(id=run_id,identity=deepcopy(identity),owner_id=owner_id,tenant_id=tenant_id,
             assignment_id=identity['assignment_id'],workspace=plan['workspace'],plan=deepcopy(plan),digest=digest,
             revision=1,continue_enabled=continue_enabled,state='running' if continue_enabled else 'paused',
             reason='ready' if continue_enabled else 'continue-off',created_at=now,
             deadline=min(now+budget['seconds'],state['assignment']['expires_at']),
             used_tokens=0,used_chunks=0,started_chunks=0,current=None,results={},tokens=tokens,stopped=False)
    result.setdefault('coding_runs',{})[run_id]=run;result['selected_coding_run']=run_id
    return result,view(run)


def view(run):
    return {k:deepcopy(run[k]) for k in ('id','revision','continue_enabled','state','reason','workspace','assignment_id','deadline','used_tokens','used_chunks','current','results','stopped')} | {
        'chunks':[dict(id=c['id'],depends_on=c['depends_on'],state=run['results'].get(c['id'],{}).get('state','pending')) for c in run['plan']['chunks']],
        'execution':deepcopy(run['plan'].get('execution')), 'checked_workspace_sha256':run.get('last_checked_workspace_sha256',run.get('checked_workspaces',{}).get(run.get('current_chunk'),'')), 'checked_outcome':run.get('last_checked_outcome',''), 'repair_attempts':deepcopy(run.get('repair_attempts',{})), 'current_chunk':run.get('current_chunk',run['current']),
        'worker_id':run.get('worker_id',run['id']), 'worker_generation':run.get('worker_generation',1), 'last_handoff':deepcopy(max(run['handovers'].values(),key=lambda h:h['generation'])) if run.get('handovers') else None,
        'goal':run['plan']['goal'], 'completion':run['plan']['completion'], 'created_at':run['created_at'], 'observations':deepcopy(run.get('observations')),
        'project':deepcopy(run['plan'].get('project')), 'project_settings':deepcopy(run.get('project_settings',run['plan'].get('project',{}).get('settings'))),
        'reserved_micros':run.get('reserved_micros',0), 'budgets':deepcopy(run['plan']['budgets']), 'tracking':deepcopy(run['plan'].get('tracking',[]))}


def selected(state, identity, project, now):
    machine.context(state,**identity,now=now)
    run=state.get('coding_runs',{}).get(state.get('selected_coding_run'))
    if run is None:return None
    if run['identity']!=identity or run['workspace']!=coding.workspace(project):raise bots.Refused('Selected task scope differs')
    return run


def refresh(state, run, now):
    if run['state']=='paused' and run['current'] is not None:
        current=run['current']
        if state['tasks'].get(current,{}).get('status')=='completed' and run['results'].get(run.get('current_chunk',current),{}).get('state')=='passed':
            run['current']=None;run['revision']+=1
    if run['state']!='running':return
    previous=(run['state'],run['reason'],run['current'],deepcopy(run['results']))
    current=run['current']
    if now>=run['deadline'] and not (len(run['results'])==len(run['plan']['chunks']) and all(v['state']=='passed' for v in run['results'].values())):
        run.update(state='limit',reason='time-budget',revision=run['revision']+1)
        task=state['tasks'].get(current)
        if task and task['status']=='queued':task['status']='cancelled'
        elif task and task['status']=='delivered':task['cancel_requested']=True
        return
    if current:
        task=state['tasks'].get(current)
        result=run['results'].get(run.get('current_chunk',current))
        if not task or task['status'] in ('unknown','failed','cancelled'):
            run.update(state='external-blocker',reason='uncertain-or-ended-operation')
        elif task['status']=='completed':
            if not result:
                run.update(state='needs-input',reason='missing-check-result')
            elif result['state']!='passed':
                run.update(state=result['state'],reason='chunk-check-stopped')
            else:run['current']=None
    if run['state']=='running' and run['current'] is None:
        if len(run['results'])==len(run['plan']['chunks']) and all(v['state']=='passed' for v in run['results'].values()):
            run.update(state='completed',reason='completion-criteria-met')
        elif not run['continue_enabled']:run.update(state='paused',reason='continue-off')
        elif now>=run['deadline']:run.update(state='limit',reason='time-budget')
    if previous!=(run['state'],run['reason'],run['current'],run['results']):run['revision']+=1


def snapshot(state, *, identity, project, now):
    result=bots._copy(state,now);run=selected(result,identity,project,now)
    if run is None:return result,dict(run=None)
    refresh(result,run,now)
    return result,dict(run=view(run))


def advance(state, *, identity, project, run_id, revision, chunk_id, now, context=None):
    machine.active_context(state,**identity,now=now)
    result=bots._copy(state,now);run=selected(result,identity,project,now)
    if run is None or run['id']!=run_id:raise bots.Refused('Selected task required')
    refresh(result,run,now)
    if run['revision']!=revision:raise bots.Refused('Task revision changed')
    if run.get('worker_id',run['id']) is None or run['state']!='running' or not run['continue_enabled'] or run['current'] is not None:
        raise bots.Refused('Task is not ready')
    chunks=run['plan']['chunks'];chunk=next((c for c in chunks if c['id']==chunk_id),None)
    if not chunk or chunk_id in run['results'] or any(run['results'].get(d,{}).get('state')!='passed' for d in chunk['depends_on']):
        raise bots.Refused('Dependency-ready declared chunk required')
    from hypermesh_service import bot_handoff
    try:prepared,token_cost=bot_handoff.submission(run,chunk,result,identity)
    except bots.Refused:
        if not run.get('checkpoint'):raise
        run.update(state='needs-input',reason='handoff-context-too-large',revision=run['revision']+1)
        return result,dict(run=view(run))
    task_id=chunk_id
    if 'execution' in run['plan']:
        from hypermesh_service.bot_repair import prepare
        task_id,prepared,token_cost=prepare(run,chunk,prepared,context)
    budget=run['plan']['budgets']
    repairing=run.get('repair_attempts',{}).get(chunk_id,0)>0
    started=run.get('started_chunks',run['used_chunks'])
    if (not repairing and started>=budget['chunks']) or now>=run['deadline'] or run['used_chunks']>=budget['chunks']*(1+run['plan'].get('execution',{}).get('max_repairs',0)) or run['used_tokens']+token_cost>budget['tokens']:
        run.update(state='limit',reason='declared-budget',revision=run['revision']+1)
        return result,dict(run=view(run))
    if any(t['status'] not in bots.TERMINAL for t in result['tasks'].values()):
        run.update(state='external-blocker',reason='existing-queue-busy',revision=run['revision']+1)
        return result,dict(run=view(run))
    result=coding.admit(result,tenant_id=run['tenant_id'],owner_id=run['owner_id'],identity=identity,
        task_id=task_id,project=project,submission_base64=prepared,now=now)
    run=result['coding_runs'][run_id]
    run.update(started_chunks=started+(not repairing),current=task_id,current_chunk=chunk_id,revision=run['revision']+1,used_chunks=run['used_chunks']+1,
               used_tokens=run['used_tokens']+token_cost,reason='chunk-dispatched')
    result['tasks'][task_id]['continue_run_id']=run_id
    result['tasks'][task_id]['worker_generation']=run.get('worker_generation',1)
    return result,dict(run=view(run))


def record(state, *, identity, project, run_id, chunk_id, outcome, output_sha256, now, feedback=None, workspace_sha256=None):
    machine.active_context(state,**identity,now=now)
    result=bots._copy(state,now);run=selected(result,identity,project,now)
    if run is None or run['id']!=run_id or run['current']!=chunk_id:raise bots.Refused('Current chunk required')
    if outcome not in ('passed','needs-input','external-blocker','limit','check-failed'):raise bots.Refused('Bounded check outcome required')
    if not re.fullmatch(r'[a-f0-9]{64}',output_sha256 or ''):raise bots.Refused('Output digest required')
    task=result['tasks'].get(chunk_id)
    if not task or task['status'] not in ('delivered','completed') or task.get('cancel_requested'):
        raise bots.Refused('Chunk authority ended')
    logical=run.get('current_chunk',chunk_id)
    if 'execution' in run['plan']:
        if not re.fullmatch(r'[a-f0-9]{64}',workspace_sha256 or ''):raise bots.Refused('Checked workspace digest required')
        run.setdefault('checked_workspaces',{})[logical]=workspace_sha256
        if outcome in ('passed','check-failed'):
            run.update(last_checked_workspace_sha256=workspace_sha256,last_checked_outcome=outcome)
    if outcome=='check-failed':
        if 'execution' not in run['plan'] or task['status']!='completed':raise bots.Refused('Completed edit attempt required')
        from hypermesh_service.bot_repair import failed
        paused=(run['state']=='paused',run['reason'])
        failed(run,logical,feedback,output_sha256)
        if paused[0]:run.update(state='paused',reason=paused[1])
        run['revision']+=1
        refresh(result,run,now)
        return result,dict(run=view(run))
    record=dict(state=outcome,output_sha256=output_sha256)
    previous=run['results'].get(logical)
    if previous and previous!=record:raise bots.Refused('Check result already recorded')
    if previous is None:
        run['results'][logical]=record;run['revision']+=1
    if run['state']=='needs-input' and run['reason']=='missing-check-result':
        run.update(state='running',reason='check-result-arrived')
    refresh(result,run,now)
    return result,dict(run=view(run))


def control(state, *, tenant_id, owner_id, run_id, revision, action, now):
    bots.owner(state,tenant_id=tenant_id,owner_id=owner_id)
    result=bots._copy(state,now);run=result.get('coding_runs',{}).get(run_id)
    if run is None or run['revision']!=revision:raise bots.Refused('Current task revision required')
    if action not in ('continue-on','continue-off','pause','stop','resume'):raise bots.Refused('Unknown task control')
    if run.get('worker_id',run['id']) is None and action!='stop':raise bots.Refused('Select a replacement worker first')
    if run['stopped'] or run['state']=='completed':raise bots.Refused('Task has ended')
    if action in ('pause','stop'):
        run.update(state='paused',reason=action,stopped=action=='stop')
        if run['current']:
            task=result['tasks'].get(run['current'])
            if task and task['status']=='queued' and action=='stop':task['status']='cancelled'
            elif task and task['status']=='delivered':task['cancel_requested']=True
    elif action=='continue-off':run['continue_enabled']=False
    elif action=='continue-on':
        run['continue_enabled']=True
        if run['state']=='paused' and run['reason']=='continue-off':run.update(state='running',reason='continue-on')
    elif action=='resume':
        queued = run['current'] is not None and result['tasks'].get(run['current'],{}).get('status')=='queued'
        if run['state']!='paused' or (run['current'] is not None and not queued):raise bots.Refused('Resolve uncertain active chunk before resume')
        run.update(state='running',reason='resumed')
    run['revision']+=1
    refresh(result,run,now)
    return result,dict(run=view(run))
