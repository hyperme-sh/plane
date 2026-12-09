#!/usr/bin/env python3
"""Start the self-host stack using the attested authority channel image."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4


AUTHORITY_REPOSITORY = 'hyperme-sh/contract-authority'
AUTHORITY_IMAGE = 'ghcr.io/hyperme-sh/hypermesh-contract-authority/runtime'
AUTHORITY_CHANNEL = f'{AUTHORITY_IMAGE}:test'
AUTHORITY_IMAGE_ENV = 'SELFHOST_VERIFIED_AUTHORITY_IMAGE'
UNVERIFIED_IMAGE = 'unverified.invalid/plane-selfhost-authority:verification-required'


def output_json(command, env):
    result = subprocess.run(command, env=env, check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(result.stdout)


def start_stack(compose, wait_timeout=None):
    docker_env = dict(os.environ)
    for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'):
        docker_env.pop(name, None)
    subprocess.run(['docker', 'pull', AUTHORITY_CHANNEL], env=docker_env, check=True)
    [local] = output_json(['docker', 'image', 'inspect', AUTHORITY_CHANNEL], docker_env)
    results = output_json([
        'gh', 'attestation', 'verify', f'oci://{AUTHORITY_CHANNEL}',
        '--repo', AUTHORITY_REPOSITORY,
        '--signer-workflow', f'{AUTHORITY_REPOSITORY}/.github/workflows/ci.yml',
        '--source-ref', 'refs/heads/main', '--format', 'json',
    ], os.environ)
    signed_digests = {
        f'{AUTHORITY_IMAGE}@sha256:{subject["digest"]["sha256"]}'
        for result in results
        for subject in result['verificationResult']['statement']['subject']
        if subject['name'] == AUTHORITY_IMAGE and 'sha256' in subject['digest']
    }
    verified = signed_digests.intersection(local.get('RepoDigests') or ())
    if not verified:
        raise ValueError('The pulled authority image does not match the verified publisher attestation')

    image_id = local['Id']
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise ValueError('Docker did not report a valid authority image ID')
    print(f'Verified authority image from {AUTHORITY_CHANNEL}: {min(verified)}', flush=True)

    # Use a private local alias so a concurrent pull of the moving tag cannot
    # replace the verified image before Compose creates either container.
    alias = f'plane-selfhost-authority:verified-{uuid4().hex}'
    subprocess.run(['docker', 'image', 'tag', image_id, alias], env=docker_env, check=True)
    try:
        docker_env[AUTHORITY_IMAGE_ENV] = alias
        up = ['up', '-d', '--build']
        if wait_timeout is not None:
            up += ['--wait', '--wait-timeout', str(wait_timeout)]
        subprocess.run([*compose, *up], env=docker_env, check=True)
    finally:
        # Only remove this invocation's alias. The channel tag and any
        # container using the image remain under Docker's normal ownership.
        subprocess.run(['docker', 'image', 'rm', '--no-prune', alias], env=docker_env, check=False,
                       stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--project-name')
    parser.add_argument('--override', type=Path)
    parser.add_argument('--wait-timeout', type=int)
    args = parser.parse_args()
    compose = ['docker', 'compose']
    if args.env_file:
        compose += ['--env-file', str(args.env_file.resolve())]
    if args.project_name:
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', args.project_name):
            parser.error('Invalid Compose project name')
        compose += ['--project-name', args.project_name]
    compose += ['-f', str(Path(__file__).with_name('compose.yaml').resolve())]
    if args.override:
        compose += ['-f', str(args.override.resolve())]
    try:
        start_stack(compose, args.wait_timeout)
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Self-host startup failed: {error}\n')


if __name__ == '__main__':
    main()
