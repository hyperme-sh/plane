#!/usr/bin/env python3
"""Qualify source/wheel/rebuilt sdist using public dependencies and no credentials."""
from pathlib import Path
import hashlib
import base64
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from xml.etree import ElementTree as ET

root = Path(__file__).resolve().parents[1]
uv = shutil.which('uv')
if uv is None:
    raise SystemExit('uv is required')
output = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
nightly = all(os.environ.get(key) == value for key, value in {
    'GITHUB_ACTIONS':'true', 'GITHUB_EVENT_NAME':'schedule',
    'GITHUB_REF':'refs/heads/main', 'NIGHTLY_SUITE':'plane-owner'}.items())
test_selection = [] if nightly else ['-m', 'not integration']
with tempfile.TemporaryDirectory(prefix='plane-public-core-', dir=os.environ.get('RUNNER_TEMP')) as directory:
    scratch = Path(directory)
    ticket_file = scratch / 'ticket-key'
    ticket_file.write_bytes(base64.b64encode(os.urandom(32)))
    # Fresh HOME/cache, no Git helpers, no ambient tokens, .netrc or checkout auth.
    env = {'PATH': os.environ['PATH'], 'HOME': str(scratch / 'home'),
           'UV_CACHE_DIR': str(scratch / 'cache'), 'TMPDIR': str(scratch / 'tmp'), 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TERMINAL_PROMPT': '0',
           'HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE': str(ticket_file),
           'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
           'ACCOUNTING_DATABASE_URL': 'postgresql://unit:unit@127.0.0.1:1/unused'}
    (scratch / 'home').mkdir()
    (scratch / 'tmp').mkdir()
    def run(*args, cwd=root):
        subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=True)
    python = subprocess.check_output([uv, 'python', 'find', '3.13'], text=True).strip()
    requirements = scratch / 'requirements.txt'
    run(uv, 'export', '--frozen', '--all-packages', '--no-emit-workspace',
        '--format', 'requirements-txt', '--output-file', requirements)
    assert 'controlplane-billing' not in requirements.read_text()
    run(uv, 'venv', '--python', python, scratch / 'venv')
    target = scratch / 'venv/bin/python'
    run(python, root / 'scripts/public-dependency-wheels.py', requirements, scratch / 'public-dependencies', uv)
    run(uv, 'pip', 'sync', '--require-hashes', '--python', target, scratch / 'public-dependencies/requirements.txt')
    dist = scratch / 'dist'
    run(uv, 'build', '--all-packages', '--out-dir', dist)
    run(target, root / "scripts/owner_legal.py", "archives", root, dist)
    tests = scratch / 'run'
    shutil.copytree(root / 'tests_core', tests / 'core')
    shutil.copytree(root / 'products/hypermesh/tests', tests / 'tests')
    shutil.copytree(root / 'products/hypermesh/src/hypermesh_service/migrations', scratch / 'owner-schema')
    env['HYPERMESH_OWNER_SCHEMA_FILE'] = str(scratch / 'owner-schema/0001.sql')
    env['HYPERMESH_TEST_OWNER_SCHEMA'] = env['HYPERMESH_OWNER_SCHEMA_FILE']
    for name in ('Dockerfile', 'Dockerfile.core'):
        shutil.copy2(root / 'products/hypermesh' / name, tests / name)
    inventories = []
    def check(form):
        run(target, root / "scripts/owner_legal.py", "installed", root)
        report = scratch / (form + '.xml')
        try:
            run(target, '-I', '-m', 'pytest', '-p', 'pytest_asyncio.plugin', '-o', 'asyncio_mode=auto', 'tests/test_bot_phone_routes.py', '-q', cwd=tests)
            run(target, '-I', '-m', 'pytest', '-p', 'pytest_asyncio.plugin', '-o', 'asyncio_mode=auto', '-o', 'asyncio_default_fixture_loop_scope=function', 'core', 'tests/test_path_b_catalog.py::test_mismatched_lease_result_cannot_replace_verified_pin_or_activate', 'tests/test_failed_lease_start.py', 'tests/test_transactional_events.py', 'tests/test_meter_gateway.py', 'tests/test_meter_forwarding.py', 'tests/test_meter_readings.py', 'tests/test_payment_outcome_api.py', 'tests/test_owner_event_relay.py::test_registered_owner_is_accepted_by_http_inbox', 'tests/test_accounting_quantity_null.py', 'tests/test_ticket_key_custody.py', 'tests/test_bot_assignment.py', 'tests/test_bot_routes.py', 'tests/test_bot_machine.py', 'tests/test_bot_machine_routes.py', 'tests/test_bot_phone.py', 'tests/test_bot_phone_routes.py', 'tests/test_client_machines.py', 'tests/test_client_mesh.py', 'tests/test_identity_authority.py', 'tests/test_feedback_identity.py', 'tests/test_schema_startup.py', 'tests/test_guard_background_work.py', 'tests/test_software_control.py', 'tests/test_offer_request.py::test_waiting_private_result_reloads_completed_job_and_retries_side_effect', 'tests/test_sustained_certification.py', 'tests/test_threshold_suggestions.py', 'tests/test_native_certification.py', 'tests/test_agent_tunnel_peer_auth.py::test_tunnel_peer_write_does_not_block_health', 'tests/test_lab_hosts.py', 'tests/test_automatic_lab_bootstrap.py', 'tests/test_certification_admin.py', 'tests/test_strix_vulkan.py::test_halo_does_not_queue_or_dispatch_legacy_jobs', 'tests/test_onboarding_certification.py::test_protocol_bound_host_cannot_use_onboarding_to_restore_certificate', 'tests/test_safety_flags.py', 'tests/test_model_owner_closure_policy.py', 'tests/test_model_inactivity_policy.py', 'tests/test_organization_self_use.py', 'tests/test_self_use_members_postgres.py', 'tests/test_payment_postgres_transport.py', 'tests/test_v0_design_drift_346.py', 'tests/test_v0_forum_test_model_lease_351.py', *test_selection, '-q', '--junitxml=' + str(report), cwd=tests)
        finally:
            if output and report.is_file():
                output.mkdir(parents=True, exist_ok=True)
                shutil.copy2(report, output / report.name)
        xml = ET.parse(report).getroot()
        cases = list(xml.iter('testcase'))
        assert cases and not list(xml.iter('skipped'))
        inventories.append(sorted((t.get('classname'), t.get('name')) for t in cases))
    run(uv, 'pip', 'install', '--python', target, '--no-deps', '-e', root / 'products/hypermesh',
        '-e', root / 'products/hypermesh/contracts')
    check('source')
    run(uv, 'pip', 'install', '--python', target, '--no-deps', '--reinstall', *sorted(dist.glob('*.whl')))
    check('wheel')
    for archive in sorted(dist.glob('*.tar.gz')):
        unpack = scratch / 'sdist' / archive.name
        with tarfile.open(archive) as tar:
            tar.extractall(unpack, filter='data')
        [project] = unpack.iterdir()
        run(uv, 'build', '--wheel', project, '--out-dir', scratch / 'rebuilt')
    run(target, root / 'scripts/owner_legal.py', 'archives', root, scratch / 'rebuilt')
    run(uv, 'pip', 'install', '--python', target, '--no-deps', '--reinstall', *sorted((scratch / 'rebuilt').glob('*.whl')))
    check('sdist')
    assert inventories[0] == inventories[1] == inventories[2]
    receipt = {'schema': 1, 'billing_installed': False, 'private_credentials': False,
               'tests_per_form': len(inventories[0]), 'forms': ['source', 'wheel', 'rebuilt-sdist'],
               'complete_self_hosted_acceptance': False,
               'artifacts': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in dist.iterdir() if p.suffix in {'.whl', '.gz'}}}
    if output:
        output.mkdir(parents=True, exist_ok=True)
        for report in scratch.glob('*.xml'):
            shutil.copy2(report, output)
        shutil.copytree(dist, output / 'dist', dirs_exist_ok=True)
        (output / 'verification.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt, indent=2))
