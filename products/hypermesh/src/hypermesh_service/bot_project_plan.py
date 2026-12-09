"""Bounded project metadata; the existing Continue owner retains all authority."""
import re
from copy import deepcopy
from hypermesh_service import bot_assignment as bots
STYLES=('kanban','vertical-slices','milestones','spike')
def settings(value):
    if not isinstance(value,dict) or set(value)!={'style','wip','completion','stop'} or value['style'] not in STYLES or type(value['wip']) is not int or not 1<=value['wip']<=16:
        raise bots.Refused('Project settings required')
    if any(not isinstance(value[k],str) or not 1<=len(value[k])<=2048 for k in ('completion','stop')):raise bots.Refused('Bounded defaults required')
    return deepcopy(value)
def validate(value,chunks,assignment):
    if not isinstance(value,dict) or set(value)!={'settings','budget','units'}:raise bots.Refused('Project metadata required')
    settings(value['settings']);units=value['units'];budget=value['budget']
    if not isinstance(units,list) or len(units)!=len(chunks):raise bots.Refused('Declared unit mapping required')
    for unit,chunk in zip(units,chunks):
        if not isinstance(unit,dict) or set(unit)!={'chunk_id','issue','outcome','scope','assignment_id'} or unit['chunk_id']!=chunk['id'] or unit['assignment_id']!=assignment:raise bots.Refused('Unit scope differs')
        if not isinstance(unit['issue'],str) or len(unit['issue'])>512 or not re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[1-9][0-9]*',unit['issue']):raise bots.Refused('Central issue required')
        if any(not isinstance(unit[k],str) or not 1<=len(unit[k])<=limit for k,limit in [('outcome',256),('scope',512)]):raise bots.Refused('Bounded unit description required')
    if not isinstance(budget,dict) or set(budget)!={'capacity','input','tools','checks','handoff','output','source','model'}:raise bots.Refused('Context budget required')
    if any(type(budget[k]) is not int or not 0<=budget[k]<=1048576 for k in ('capacity','input','tools','checks','handoff','output')) or sum(budget[k] for k in ('input','tools','checks','handoff','output'))!=budget['capacity']:raise bots.Refused('Context allocation differs')
    if budget['source'] not in ('configured-model-limit','unknown-conservative') or not isinstance(budget['model'],str) or len(budget['model'])>1024:raise bots.Refused('Capacity source required')
    return deepcopy(value)
def change(state,*,tenant_id,owner_id,run_id,revision,value,now):
    bots.owner(state,tenant_id=tenant_id,owner_id=owner_id)
    result=bots._copy(state,now);run=result.get('coding_runs',{}).get(run_id)
    if not run or run['revision']!=revision or 'project' not in run['plan']:raise bots.Refused('Current planned task required')
    # Display/planning defaults only: immutable submissions, progress, budgets,
    # assignment and permission scope remain unchanged. New defaults apply to a
    # future task; active chunk stop/completion text never changes under a worker.
    run['project_settings']=settings(value);run['revision']+=1
    from hypermesh_service.bot_continue import view
    return result,dict(run=view(run))
