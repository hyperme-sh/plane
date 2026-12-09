"""Task spending admission under the existing bot-row transaction."""
import re
from hypermesh_service import bot_assignment as bots, bot_machine as machine

MAX_MICROS = 1_000_000_000_000


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'currency', 'limit_micros'}
            or not isinstance(value['currency'], str) or not re.fullmatch('[A-Z]{3}', value['currency'])
            or type(value['limit_micros']) is not int or not 0 <= value['limit_micros'] <= MAX_MICROS):
        raise bots.Refused('Currency and integer monetary limit required')


def reserve(state, *, identity, task_id, operation_id, request_sha256, attempt_id,
            currency, maximum_micros, price_source, now):
    # Renew the exact current operation; this includes worker-generation fencing.
    result, _ = machine.operation(state, identity=identity, task_id=task_id,
        operation_id=operation_id, request_sha256=request_sha256, command='check', now=now)
    task = result['tasks'][task_id]
    run = result.get('coding_runs', {}).get(task.get('continue_run_id'))
    if not run or run['state']!='running' or run['stopped'] or 'money' not in run['plan']['budgets']:
        raise bots.Refused('Monetary task budget required')
    budget = run['plan']['budgets']['money']
    validate(budget)
    if (currency != budget['currency'] or type(maximum_micros) is not int
            or not 0 <= maximum_micros <= MAX_MICROS or not isinstance(price_source, str)
            or not 1 <= len(price_source) <= 512 or bots._id(attempt_id) != attempt_id
            or attempt_id == '00000000-0000-0000-0000-000000000000'):
        raise bots.Refused('Bounded price admission required')
    attempts = run.setdefault('money_attempts', {})
    if attempt_id in attempts or len(attempts) >= 128:
        raise bots.Refused('Spending attempt already consumed or full')
    used = run.get('reserved_micros', 0)
    if maximum_micros > budget['limit_micros'] - used:
        run.update(state='limit', reason='monetary-budget', revision=run['revision']+1)
        return result, dict(admitted=False, reason='monetary-budget')
    # No automatic refund: uncertain provider outcomes retain their full bound.
    attempts[attempt_id] = dict(task_id=task_id, operation_id=operation_id,
        maximum_micros=maximum_micros, currency=currency, price_source=price_source)
    run['reserved_micros'] = used + maximum_micros
    run['revision'] += 1
    return result, dict(admitted=True, attempt_id=attempt_id, currency=currency,
                        maximum_micros=maximum_micros)
