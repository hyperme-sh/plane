"""Networkless final-image check; no payment simulator or private credentials."""
import hashlib
from importlib import metadata, util
import os
import sys

from fastapi.testclient import TestClient
from hypermesh_service.app import create_app

assert (os.getuid(), os.getgid()) == (65532, 65532)
assert util.find_spec('controlplane_billing') is None
for name in ('hypermesh-service', 'host-binding-store'):
    dist = metadata.distribution(name)
    assert dist.metadata['License-Expression'] == 'Apache-2.0'
    files = [f for f in dist.files if str(f).endswith('.dist-info/licenses/LICENSE')]
    assert len(files) == 1
    assert hashlib.sha256(dist.locate_file(files[0]).read_bytes()).hexdigest() == os.environ['CORE_LICENSE_SHA256']
app = create_app(enable_db_middleware=False, test_event_sink=[])
with TestClient(app) as client:
    response = client.get('/api/v1/hypermesh/classes')
    assert response.status_code == 200 and response.json()
    assert client.post('/api/v1/hypermesh/internal/billing/allocate', json={}).status_code == 404
assert not any(n == 'controlplane_billing' or n.startswith('controlplane_billing.') for n in sys.modules)
print('Core image: app lifespan/catalog, absent billing, and exact Apache licenses verified')
