"""Bound main runtime retention and keep PR receipts safe from storage quota."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github' / 'workflows'
IMAGE_NAMES = ('tested-runtime-image', 'tested-core-runtime-image')
PR_UPLOAD_WORKFLOWS = ('service.yml', 'preparation.yml')
MAIN_HANDOFF = "if: github.event_name == 'push' && github.ref == 'refs/heads/main'"


def steps(text):
    lines = text.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if line.startswith('      - ')]
    starts.append(len(lines))
    return [''.join(lines[start:end]) for start, end in zip(starts, starts[1:])]


def uploads():
    found = []
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for step in steps(path.read_text()):
            if 'actions/upload-artifact@' not in step:
                continue
            for name in IMAGE_NAMES:
                if f'\n          name: {name}\n' in step:
                    found.append((path.name, name, step))
    return found


def test_runtime_images_use_registry_handoff_instead_of_actions_archives():
    assert not uploads()
    for filename in ('service.yml', 'core.yml'):
        assert 'docker save ' not in (WORKFLOWS / filename).read_text()


def test_saved_runtime_images_are_not_picked_up_by_other_artifacts():
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for step in steps(path.read_text()):
            if 'docker save ' not in step:
                continue
            assert MAIN_HANDOFF in step, path.name
            assert 'actions/upload-artifact@' not in step
    core = (WORKFLOWS / 'core.yml').read_text()
    for step in steps(core):
        if '\n          name: public-core\n' in step:
            assert 'CORE_RUNTIME_OUTPUT' not in step
            assert 'image.tar' not in step
            assert 'plane-core-runtime' not in step


def test_pull_request_workflows_have_no_ungated_runtime_image_upload():
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for step in steps(path.read_text()):
            if 'actions/upload-artifact@' not in step:
                continue
            if not any(name in step for name in ('runtime-image', 'image.tar')):
                continue
            assert MAIN_HANDOFF in step, path.name


def workflow_upload_steps(text):
    """Return (job_if, step) for each upload-artifact step after jobs:."""
    lines = text.splitlines(keepends=True)
    seen_jobs = False
    job_if = ''
    step_start = None
    found = []

    def flush(end):
        nonlocal step_start
        if step_start is None:
            return
        step = ''.join(lines[step_start:end])
        if 'actions/upload-artifact@' in step:
            found.append((job_if, step))
        step_start = None

    for index, line in enumerate(lines):
        if line.startswith('jobs:'):
            seen_jobs = True
            continue
        if not seen_jobs:
            continue
        if line.startswith('  ') and not line.startswith('   ') and line.rstrip().endswith(':'):
            flush(index)
            job_if = ''
            continue
        if line.startswith('    if:') and step_start is None:
            job_if = line.strip()
            continue
        if line.startswith('      - '):
            flush(index)
            step_start = index
    flush(len(lines))
    return found


def _artifact_name(step):
    for line in step.splitlines():
        stripped = line.strip()
        if stripped.startswith('name:') and 'upload' not in stripped:
            return stripped.split(':', 1)[1].strip()
    return ''


def _excluded_from_pull_request(job_if, step):
    gates = [job_if] if job_if else []
    gates.extend(line.strip() for line in step.splitlines() if line.strip().startswith('if:'))
    condition = ' '.join(gates)
    return "github.event_name == 'push'" in condition or "github.ref == 'refs/heads/main'" in condition


def test_main_build_publishes_its_own_qualified_image():
    for filename, build, publish in (
        ('core.yml', 'public-core', 'publish-core'),
        ('contract.yml', 'package', 'publish-contract'),
        ('service.yml', 'package', 'publish-test-image'),
    ):
        workflow = yaml.load((WORKFLOWS / filename).read_text(), Loader=yaml.BaseLoader)
        assert workflow['permissions'] == {'contents': 'read'}
        jobs = workflow['jobs']
        assert 'packages' not in jobs[build].get('permissions', {})
        writer = jobs[publish]
        assert writer['if'] == MAIN_HANDOFF.removeprefix('if: ')
        assert writer['permissions']['packages'] == 'write'
        assert 'needs' not in writer
        ids = [step.get('id') for step in writer['steps']]
        binding = 'bind' if filename == 'core.yml' else 'handoff'
        assert ids.index(binding) < ids.index('registry')
        assert any(step.get('uses', '').startswith('actions/checkout@') for step in writer['steps'])
        assert not any('upload-artifact' in step.get('uses', '') for step in writer['steps'])


def test_only_on_demand_core_qualification_retains_an_actions_artifact():
    for workflow in WORKFLOWS.glob("*.yml"):
        uploads = workflow_upload_steps(workflow.read_text())
        if workflow.name != 'core.yml':
            assert not uploads, workflow.name
            continue
        [(_, upload)] = uploads
        assert "if: steps.candidate.outputs.digest != ''" in upload
        assert 'name: core-candidate-${{ steps.candidate.outputs.digest }}' in upload
        assert 'retention-days: 7' in upload
        jobs = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)['jobs']
        core_steps = jobs['public-core']['steps']
        archive = next(step for step in core_steps if step.get('id') == 'archive')
        result = next(step for step in core_steps if step.get('id') == 'candidate')
        assert archive['if'] == "github.event_name == 'workflow_dispatch' && github.ref_type == 'branch'"
        assert 'docker-daemon:$image' in archive['run']
        assert 'skopeo copy "$archive" "docker-daemon:$image"' in archive['run']
        runtime = next(step for step in core_steps if step.get('name') == 'Check the Core runtime in the prepared image')
        assert core_steps.index(archive) < core_steps.index(runtime) < core_steps.index(result)
        assert 'git rev-parse HEAD' in result['run']
        assert 'skopeo inspect --raw' in result['run']


def test_core_publisher_receives_the_audited_image_without_a_new_layer():
    workflow = (WORKFLOWS/'core.yml').read_text()
    bind = next(step for step in steps(workflow) if 'Bind the exact audited core image' in step)
    assert 'docker tag "$base" "$candidate"' in bind
    assert 'docker build' not in bind
    assert 'COPY ' not in bind
    assert 'docker image inspect "$base"' in bind
    assert 'docker image inspect "$candidate"' in bind


def test_core_channel_advances_from_the_qualified_current_main_tag():
    jobs = yaml.safe_load((WORKFLOWS / 'core.yml').read_text())['jobs']
    publisher = jobs['publish-core']
    assert publisher['if'] == MAIN_HANDOFF.removeprefix('if: ')
    assert publisher['concurrency']['cancel-in-progress'] is False
    candidate, channel, _cleanup = publisher['steps'][-3:]
    assert 'docker pull "$tag"' in candidate['run']
    assert 'docker image inspect "$tag"' in candidate['run']
    assert channel['env']['SOURCE_TAG'] == '${{ steps.registry.outputs.tag }}'
    assert channel['env']['EXPECTED_DIGEST'] == '${{ steps.registry.outputs.digest }}'
    script = channel['run']
    assert 'repo=ghcr.io/hyperme-sh/plane/core' in script
    assert 'channel="$repo:test"' in script
    assert script.index('[[ "$current" != "$GITHUB_SHA" ]]') < script.index('imagetools create')
    assert '--tag "$channel" "$repo:$SOURCE_TAG"' in script
    assert script.index('DOCKER_CONFIG="$scratch/anonymous"') < script.index('docker pull "$channel"')
    assert '{"auths":{"ghcr.io":{}}}' in script
    assert '== "$EXPECTED_DIGEST"' in script


def test_stable_core_reuses_the_authorized_release_and_its_qualified_tag():
    workflow = yaml.load((WORKFLOWS / 'publish-stable-runtime.yml').read_text(), Loader=yaml.BaseLoader)
    assert set(workflow['on']) == {'workflow_dispatch'}
    job = workflow['jobs']['publish']
    assert job['if'] == "github.ref == 'refs/heads/main'"
    core_candidate, hosted_release, core_release = job['steps']
    assert job['needs'] == 'qualify-hosted'
    qualify = workflow['jobs']['qualify-hosted']
    assert qualify['permissions']['packages'] == 'read'
    assert 'actions/workflows/core.yml/runs' in core_candidate['run']
    assert '-f branch=main -f event=push -f status=success -f head_sha="$revision"' in core_candidate['run']
    assert 'git/ref/tags/$source_tag' in core_candidate['run']
    assert 'source_tag="core/$VERSION_TAG"' in core_candidate['run']
    admission = yaml.load((WORKFLOWS / 'release-admission.yml').read_text(), Loader=yaml.BaseLoader)
    assert admission['on']['push']['tags'] == ['**', '!core/**', '!test-*']
    assert '.head_sha == $revision' in core_candidate['run']
    assert '.path == ".github/workflows/core.yml"' in core_candidate['run']
    assert 'filter=all' in core_candidate['run']
    assert core_candidate['env']['CORE_RUN'] == '${{ inputs.core_qualification_run }}'
    assert 'Dockerfile.core?ref=$revision' in core_candidate['run']
    assert 'CORE_EXPECTED_DIGEST' in core_candidate['run']
    assert hosted_release['if'] == '${{ !inputs.core_only }}'
    assert 'Qualified core ' in core_candidate['run']
    assert 'bash scripts/qualified-hosted-tag.sh "$VERSION_TAG"' in qualify['steps'][1]['run']
    assert 'needs.qualify-hosted.outputs.digest' in hosted_release['env']['digest']
    assert not any('actions/checkout@' in step.get('uses', '') for step in job['steps'])
    hosted = (WORKFLOWS.parent.parent / 'scripts/qualified-hosted-tag.sh').read_text()
    assert '/packages/container/plane%2Fruntime/versions' in hosted
    assert 'commits/refs/tags/$tag' in hosted
    assert 'products/hypermesh/pyproject.toml?ref=$revision' in hosted
    assert '$published == "" or $digest == $published' in hosted
    assert core_release['env']['VERSION_TAG'] == '${{ inputs.version }}'
    assert core_release['env']['CORE_TAG'] == '${{ steps.core.outputs.tag }}'
    script = core_release['run']
    assert 'repository=ghcr.io/hyperme-sh/plane/core' in script
    assert 'source="$repository:$CORE_TAG"' in script
    assert '"docker://$source" "dir:$snapshot"' in script
    assert '--name "core-candidate-${CORE_DIGEST#sha256:}"' in script
    assert 'oci-archive:$candidate/core.oci.tar:core' in script
    assert 'sha256sum --check --status' in script
    assert 'DOCKER_CONFIG="$anonymous" resolved_digest' in script
    assert '$repository@' not in script
    assert 'target="$repository:$VERSION_TAG"' in script
    assert 'minor_version="${VERSION_TAG%.*}"' in script
    assert '"dir:$snapshot" "docker://$target"' in script
    assert '"dir:$snapshot" "docker://$minor"' in script
    assert 'verify_release "$target"' in script
    assert 'verify_release "$minor"' in script


def test_core_is_selected_by_tag_in_templates_workflows_and_docs():
    for directory in ('.github/workflows', 'deployment', 'docs', 'products', 'selfhost'):
        for path in (ROOT / directory).rglob('*'):
            if path.suffix in {'.md', '.yaml', '.yml', '.tpl'}:
                assert 'ghcr.io/hyperme-sh/plane/core@' not in path.read_text(), path


def test_image_qualifier_uses_its_own_dockerfile(tmp_path):
    import os
    import subprocess
    tools=tmp_path/'bin';tools.mkdir()
    stub=tools/'docker'
    stub.write_text("""#!/usr/bin/env python3
import os,sys,shutil
from pathlib import Path
args=sys.argv[1:]
if args[0]=='build':
    assert Path(args[args.index('-f')+1]).resolve()==Path(os.environ['EXPECTED_DOCKERFILE']).resolve()
elif args[0]=='create':print('unit-container')
elif args[0]=='cp':shutil.copyfile('tested-dist.zip',args[2])
elif args[0]!='rm':raise AssertionError(args)
""")
    stub.chmod(0o755)
    dist=tmp_path/'qualified';dist.mkdir()
    (dist/'unit.whl').write_bytes(b'unit wheel')
    (dist/'unit.tar.gz').write_bytes(b'unit source')
    env=dict(os.environ,PATH=str(tools)+os.pathsep+os.defpath,
             GITHUB_WORKSPACE=str(tmp_path/'unrelated-workspace'),GITHUB_SHA='unit',
             EXPECTED_DOCKERFILE=str(ROOT/'scripts/Dockerfile.qualified'))
    subprocess.run(['bash',str(ROOT/'scripts/qualify-ci-image.sh'),str(dist),'unit-image'],
                   cwd=tmp_path,env=env,check=True)


def test_azure_identity_is_isolated_from_repository_code():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/publish-azure-runtime.yml").read_text()
    qualify, publish = workflow.split("  publish:\n")
    assert "actions/checkout@" in qualify and "id-token: write" not in qualify
    assert "needs: qualify" in publish and "id-token: write" in publish
    assert "needs.qualify.outputs.digest" in publish
    assert "ACR_NAME: ${{ vars.ACR_NAME }}" in publish
    assert 'registry="$ACR_NAME"' in publish
    assert "actions/checkout@" not in publish and "bash scripts/" not in publish
