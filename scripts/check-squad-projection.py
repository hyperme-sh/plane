"""Verify ACL's signed fixture using Plane's actual lookup parser."""
import json
import sys

from fastapi import HTTPException
from hypermesh_service import squad_acl as acl


data = json.load(sys.stdin)
forum = data['forum']
_, owner = acl._journal(forum)
assert owner and owner != data['currentKey']
snapshot = dict(completeThrough=data['at'], audience=data['audience'],
                rows=data['rows'], currentKey=data['currentKey'])


def lookup(value):
    return acl._lookup_snapshot(value, data['audience'], data['at'], owner, data['delegationId'])


grant = lookup(snapshot)
acl.verify_delegation_for_forum(grant, forum_id=forum, agent=data['agent'])
for change, code in [({'currentKey': owner}, 'squad_delegation_missing'),
                     ({'rows': data['revoked']}, 'squad_delegation_revoked')]:
    try:
        lookup(snapshot | change)
    except HTTPException as exc:
        assert exc.status_code == 403 and exc.detail['code'] == code
    else:
        raise AssertionError('Unexpected active grant')
print('Signed Squad approval, Plane lookup and revocation passed')
