#!/usr/bin/env python3
"""Prove durable real-owner startup/replay; never claim real-host acceptance."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

from configure import configure
from start import AUTHORITY_CHANNEL, AUTHORITY_IMAGE, AUTHORITY_IMAGE_ENV, UNVERIFIED_IMAGE, start_stack


def check_startup_contract():
    local_config = 'sha256:' + 'a' * 64
    manifest = 'b' * 64
    registry_digest = 'sha256:' + manifest
    local = [{'Id': local_config, 'RepoDigests': [f'{AUTHORITY_IMAGE}@{registry_digest}']}]
    attestation = [{'verificationResult': {'statement': {'subject': [
        {'name': AUTHORITY_IMAGE, 'digest': {'sha256': manifest}},
    ]}}}]
    compose = ['docker', 'compose', '-f', 'contract.yaml']
    with (patch.dict(os.environ, {'GH_TOKEN': 'unit-only'}),
          patch('start.subprocess.run') as run,
          patch('start.output_json', side_effect=[local, attestation]) as output):
        start_stack(compose, wait_timeout=240)
        pull, tag, up, cleanup = run.call_args_list
        alias = tag.args[0][-1]
        assert pull.args[0] == ['docker', 'pull', AUTHORITY_CHANNEL]
        assert tag.args[0] == ['docker', 'image', 'tag', local_config, alias]
        assert up.args[0] == [*compose, 'up', '-d', '--build', '--wait', '--wait-timeout', '240']
        assert up.kwargs['env'][AUTHORITY_IMAGE_ENV] == alias
        assert 'GH_TOKEN' not in up.kwargs['env'] and 'GITHUB_TOKEN' not in up.kwargs['env']
        assert cleanup.args[0] == ['docker', 'image', 'rm', '--no-prune', alias]
        assert output.call_args_list[0].args[0] == ['docker', 'image', 'inspect', AUTHORITY_CHANNEL]
        assert output.call_args.args[0] == [
            'gh', 'attestation', 'verify', f'oci://{AUTHORITY_CHANNEL}',
            '--repo', 'hyperme-sh/contract-authority',
            '--signer-workflow', 'hyperme-sh/contract-authority/.github/workflows/ci.yml',
            '--source-ref', 'refs/heads/main', '--format', 'json',
        ]
        assert output.call_args.args[1]['GH_TOKEN'] == 'unit-only'

    for verification, expected_error in (
        ([{'verificationResult': {'statement': {'subject': [
            {'name': AUTHORITY_IMAGE, 'digest': {'sha256': 'c' * 64}},
        ]}}}], ValueError),
        ([], ValueError),
        (subprocess.CalledProcessError(1, 'gh attestation verify'), subprocess.CalledProcessError),
    ):
        with patch('start.subprocess.run') as run, patch('start.output_json', side_effect=[local, verification]):
            try:
                start_stack(compose)
            except expected_error:
                pass
            else:
                raise AssertionError('Unverified authority startup must fail')
            assert [call.args[0] for call in run.call_args_list] == [['docker', 'pull', AUTHORITY_CHANNEL]]


def check_config_contract():
    with TemporaryDirectory(prefix='plane-selfhost-config-') as directory:
        root = Path(directory)
        configure(root)
        compose_file = root / 'compose.yaml'
        shutil.copyfile(Path(__file__).with_name('compose.yaml'), compose_file)
        command = [
            'docker', 'compose', '--env-file', str(root / '.env'),
            '-p', 'plane-selfhost-contract', '-f', str(compose_file), 'config', '--format', 'json',
        ]
        env = dict(os.environ)
        env.pop(AUTHORITY_IMAGE_ENV, None)
        unverified = json.loads(subprocess.check_output(command, env=env, text=True))
        for name in ('authority', 'authority-migrate'):
            assert unverified['services'][name]['image'] == UNVERIFIED_IMAGE

        image = 'plane-selfhost-authority:verified-contract'
        env[AUTHORITY_IMAGE_ENV] = image
        rendered = subprocess.check_output(command, env=env, text=True)
        config = json.loads(rendered)
        services = config['services']
        authority, migration = services['authority'], services['authority-migrate']
        assert authority['image'] == migration['image'] == image
        assert authority['pull_policy'] == migration['pull_policy'] == 'never'
        assert all('build' not in service and not service.get('volumes') for service in (authority, migration))
        assert 'contracts.sqlite3' not in rendered
        assert 'authority-data' not in config['volumes']
        assert 'CONTRACT_AUTHORITY_TEST_DATABASE' not in rendered
        assert 'CONTRACT_AUTHORITY_DB' not in authority['environment']
        assert migration['entrypoint'] == ['/app/.venv/bin/hypermesh-contract-authority-migrate']
        assert migration['depends_on']['bootstrap']['condition'] == 'service_completed_successfully'
        assert services['bootstrap']['user'] == '0:0'
        assert services['plane']['user'] == '10001:10001'
        assert authority['depends_on']['authority-migrate']['condition'] == 'service_completed_successfully'

        passwords = set()
        for service, variable, secret, role in (
            (authority, 'CONTRACT_AUTHORITY_DATABASE_URL_FILE', 'authority-database-url', 'authority_runtime'),
            (migration, 'CONTRACT_AUTHORITY_MIGRATION_URL_FILE', 'authority-migration-url', 'authority_migration'),
        ):
            assert service['environment'][variable] == f'/run/secrets/{secret}'
            expected = {secret, 'postgres-tls-cert'}
            if service is authority:
                expected.add('authority-token')
            assert {entry['source'] for entry in service['secrets']} == expected
            path = Path(config['secrets'][secret]['file'])
            assert path.stat().st_mode & 0o777 == 0o444
            dsn = urlsplit(path.read_text().strip())
            assert (dsn.scheme, dsn.username, dsn.hostname, dsn.port, dsn.path) == (
                'postgresql', role, 'postgres', 5432, '/contract_authority',
            )
            assert parse_qs(dsn.query) == {
                'sslmode': ['verify-full'], 'sslrootcert': ['/run/secrets/postgres-tls-cert'],
            }
            assert dsn.password and len(dsn.password) >= 32 and dsn.password not in rendered
            passwords.add(dsn.password)
        assert len(passwords) == 2
        cert = Path(config['secrets']['postgres-tls-cert']['file'])
        key = Path(config['secrets']['postgres-tls-key']['file'])
        assert key.stat().st_mode & 0o777 == 0o400
        subprocess.run([
            'openssl', 'verify', '-CAfile', cert, '-purpose', 'sslserver',
            '-verify_hostname', 'postgres', cert,
        ], check=True, stdout=subprocess.DEVNULL)


if sys.argv[1:] == ['--contract']:
    check_startup_contract()
    check_config_contract()
    print('Self-host Compose, publisher verification and authority secret contracts passed')
    raise SystemExit(0)

project = sys.argv[1]
compose = ['docker', 'compose', '-p', project, '-f', str(Path(__file__).with_name('compose.yaml'))]
if os.environ.get('SELFHOST_CI_NETWORK'):
    compose[2:2]=['--env-file',os.environ['SELFHOST_CI_ENV_FILE']]
    compose+=['-f',os.environ['SELFHOST_CI_COMPOSE_FILE']]



def plane(code, data=None):
    result = subprocess.run(compose + ['exec', '-T', 'plane', '/app/.venv/bin/python', '-I', '-c', code],
        input=json.dumps(data) if data else '', text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError('Stack probe failed; inspect service logs privately')
    return json.loads(result.stdout.strip().splitlines()[-1])


health = '''import json, os, httpx
from sqlalchemy import create_engine, text
from importlib.util import find_spec
assert find_spec('controlplane_billing') is None
assert os.getuid() != 0
engine=create_engine(os.environ['DATABASE_URL'].replace('postgresql://','postgresql+psycopg://'))
with engine.connect() as db:
 role=db.execute(text('SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user')).one()
 assert not any(role)
 assert db.execute(text('SELECT current_schema()')).scalar_one()=='plane_owner'
 from hypermesh_service.owner_version import expected_digest, version_matches
 assert version_matches(db.execute(text('SELECT revision,sha256 FROM owner_schema_version')).all(), expected_digest())
from hypermesh_service.schema_startup import main
assert main()==0
for path in ('ready','classes'):
 response=httpx.get('http://127.0.0.1:8000/api/v1/hypermesh/'+path)
 assert response.status_code==200
print(json.dumps({'durable_sql': True, 'runtime_superuser': False, 'billing_installed': False}))
'''
fulfill = '''import asyncio,json,sys,uuid
from hypermesh_service.self_use_contract import configured_authority
request=json.load(sys.stdin)
request['tenant_id']=uuid.UUID(request['tenant_id']); request['lease_id']=uuid.UUID(request['lease_id'])
async def check():
 client=configured_authority(); assert client is not None
 contract=await client.fulfill(**request)
 print(json.dumps({'id':str(contract),'until':client.take_acknowledged_until(contract).isoformat()}))
asyncio.run(check())
'''
request = {'tenant_id':str(uuid.uuid4()),'lease_id':str(uuid.uuid4()),'reserved_hours':1,
    'renter_subject':str(uuid.uuid4()),'host_subject':str(uuid.uuid4())}
initial = plane(health)
first = plane(fulfill, request)
assert plane(fulfill, request) == first
subprocess.run(compose + ['restart', 'authority', 'plane'], check=True, stdout=subprocess.DEVNULL)
for _ in range(90):
    try:
        assert plane(health) == initial
        assert plane(fulfill, request) == first
        break
    except RuntimeError:
        time.sleep(1)
else:
    raise SystemExit('Durable stack did not recover after restart')
print(json.dumps(initial | {'authority_http':True,'restart_preserved_contract':True,
    'private_credentials':False,'complete_self_hosted_acceptance':False}, indent=2))
