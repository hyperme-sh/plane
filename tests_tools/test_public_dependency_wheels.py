"""Public build provenance must reject unpinned or substituted dependency sources."""
import importlib.util
from pathlib import Path
import subprocess
import pytest

spec = importlib.util.spec_from_file_location('public_wheels', Path(__file__).resolve().parents[1] / 'scripts/public-dependency-wheels.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.mark.parametrize('source', [
    'owner @ git+https://github.com/hyperme-sh/owner.git@main',
    '-owner @ git+https://github.com/hyperme-sh/owner.git@' + 'a'*40,
    'owner @ git+https://github.com/unreviewed/owner.git@' + 'a'*40,
    'owner @ git+https://token@github.com/hyperme-sh/owner.git@' + 'a'*40,
])
def test_unpinned_or_foreign_sources_fail_before_fetch(tmp_path, monkeypatch, source):
    requirements = tmp_path / 'requirements.txt'; requirements.write_text(source + '\n')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('Unexpected fetch'))
    with pytest.raises(ValueError): module.prepare(requirements, tmp_path / 'build')


def test_wrong_fetched_revision_never_builds(tmp_path, monkeypatch):
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('owner @ git+https://github.com/hyperme-sh/owner.git@' + 'a'*40 + '\n')
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda command, **kw: calls.append(command))
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: 'b'*40 + '\n')
    with pytest.raises(ValueError): module.prepare(requirements, tmp_path / 'build')
    assert len(calls) == 2 and all(command[0] == 'git' for command in calls)


def test_preserves_registry_hashes_and_binds_built_wheel_bytes(tmp_path, monkeypatch):
    import hashlib
    from zipfile import ZipFile
    requirements = tmp_path / 'requirements.txt'
    registry = 'registry==1.0 \\\n    --hash=sha256:' + 'b' * 64 + '\n'
    requirements.write_text(registry + 'owner @ git+https://github.com/hyperme-sh/owner.git@' + 'a'*40 + '\n')
    def run(command, **kwargs):
        if command[0] == 'uv':
            dist = Path(command[-1]); dist.mkdir(parents=True)
            with ZipFile(dist / 'owner-1.0-py3-none-any.whl', 'w') as wheel:
                wheel.writestr('owner-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: owner\nVersion: 1.0\n')
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: 'a'*40+'\n')
    result = module.prepare(requirements, tmp_path / 'build').read_text()
    wheel = next((tmp_path/'build').glob('dependency-*/dist/*.whl'))
    assert result.startswith(registry)
    assert f'{wheel.as_uri()} --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}' in result


def test_checked_in_fixture_inventory_matches_current_lock():
    import hashlib
    import json
    import tomllib
    root=Path(__file__).resolve().parents[1]
    locked={entry['name']:entry for entry in tomllib.loads((root/'uv.lock').read_text())['package']
            if 'git' in entry['source']}
    directory=root/'tests_artifacts/dependencies'
    records=json.loads((directory/'manifest.json').read_text())['dependencies']
    assert {record['distribution'] for record in records}==set(locked)
    for record in records:
        entry=locked[record['distribution']]
        assert entry['source']['git'].endswith('#'+record['dependency_revision'])
        assert record['artifact_revision']==record['dependency_revision']
        assert entry['version']==record['version']
        if record['distribution']!='controlplane-accounting':
            assert hashlib.sha256((directory/record['wheel']).read_bytes()).hexdigest()==record['sha256']
