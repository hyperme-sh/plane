"""Bounded task observations for advisory recommendations, never control input."""
from copy import deepcopy
from hypermesh_service import bot_assignment as bots
COUNTS=('corrections','stale_assumptions','tool_failures','scope_drift','context_used','context_capacity','cost_micros')
def validate(value,now):
    if not isinstance(value,dict) or set(value)-set(COUNTS)-{'observed_at','failed_approaches','owns_task','files','blockers','next_step'}:raise bots.Refused('Bounded observations required')
    at=value.get('observed_at')
    if type(at) is not int or at<0 or at>now:raise bots.Refused('Observation time required')
    for k in COUNTS:
        v=value.get(k)
        if v is not None and (type(v) is not int or not 0<=v<=1000000000):raise bots.Refused('Bounded observation count required')
    if value.get('owns_task') is not None and type(value['owns_task']) is not bool:raise bots.Refused('Ownership observation must be explicit')
    for k,n,limit in [('failed_approaches',32,128),('files',16,512),('blockers',16,512)]:
        items=value.get(k,[])
        if not isinstance(items,list) or len(items)>n or any(not isinstance(s,str) or not 1<=len(s)<=limit for s in items):raise bots.Refused('Bounded observation list required')
    if not isinstance(value.get('next_step',''),str) or len(value.get('next_step',''))>1024:raise bots.Refused('Bounded next step required')
    return deepcopy(value)
def update(state,*,tenant_id,owner_id,run_id,revision,observations,now):
    bots.owner(state,tenant_id=tenant_id,owner_id=owner_id);result=bots._copy(state,now);run=result.get('coding_runs',{}).get(run_id)
    if not run or run['revision']!=revision:raise bots.Refused('Current task revision required')
    run['observations']=validate(observations,now);run['revision']+=1
    from hypermesh_service.bot_continue import view
    return result,dict(run=view(run))
