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


def test_legacy_runtime_archives_stay_removed():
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
        ('contract.yml', 'package', 'publish-contract'),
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


def test_main_runtime_handoff_and_on_demand_core_retention():
    for workflow in WORKFLOWS.glob("*.yml"):
        uploads = workflow_upload_steps(workflow.read_text())
        if workflow.name == 'service.yml':
            [(condition, upload)] = uploads
            assert condition == MAIN_HANDOFF
            assert 'name: checked-runtime' in upload
            assert 'path: ${{ runner.temp }}/checked-runtime.tar' in upload
            assert 'retention-days: 1' in map(str.strip, upload.splitlines())
            mirror = (WORKFLOWS / 'publish-azure-runtime.yml').read_text()
            assert 'actions/download-artifact@' in mirror
            assert 'name: checked-runtime' in mirror
            continue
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


def test_core_is_published_by_the_same_main_workflow_using_the_allocated_tag():
    caller = yaml.load((WORKFLOWS / 'service.yml').read_text(), Loader=yaml.BaseLoader)
    core = yaml.load((WORKFLOWS / 'core.yml').read_text(), Loader=yaml.BaseLoader)
    assert caller['jobs']['publish-core']['uses'] == './.github/workflows/core.yml'
    assert caller['jobs']['publish-core']['with']['version'] == '${{ needs.tag.outputs.version }}'
    assert core['jobs']['publish-core']['if'] == MAIN_HANDOFF.removeprefix('if: ')
    assert core['jobs']['publish-core']['steps'][-1]['run'].endswith('bash scripts/publish-version-image.sh\n')


def test_core_advance_aliases_exclude_obsolete_test_channel():
    core = (WORKFLOWS / 'core.yml').read_text()
    assert 'GHCR_IMAGE: ghcr.io/hyperme-sh/plane/core' in core
    assert 'CORE_ALIASES: "true"' in core
    assert 'steps.recover' not in core
    assert 'imagetools create' not in core
    publisher = (ROOT / 'scripts/publish-version-image.sh').read_text()
    assert 'for tag in latest "${VERSION_TAG%.*}"' in publisher
    assert '--all "$snapshot" "docker://$GHCR_IMAGE:$tag"' in publisher
    assert 'for tag in latest test' not in publisher
    assert 'plane/core:test' not in core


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


def test_azure_identity_is_limited_to_the_registry_mirror():
    caller = yaml.load((WORKFLOWS / 'service.yml').read_text(), Loader=yaml.BaseLoader)
    mirror = yaml.load((WORKFLOWS / 'publish-azure-runtime.yml').read_text(), Loader=yaml.BaseLoader)
    assert caller['jobs']['mirror']['permissions']['id-token'] == 'write'
    assert 'digest' not in caller['jobs']['mirror']['with']
    assert all('id-token' not in job.get('permissions', {}) for name, job in caller['jobs'].items() if name != 'mirror')
    assert mirror['jobs']['publish']['environment'] == 'plane-azure-release'
