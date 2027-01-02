import importlib.util
import json
from pathlib import Path
import shutil
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('dependency_fixture', ROOT/'scripts/verify_dependency_fixtures.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def root(tmp_path):
    shutil.copytree(ROOT/'tests_artifacts', tmp_path/'tests_artifacts')
    for name in ['pyproject.toml', 'uv.lock']:
        shutil.copyfile(ROOT/name, tmp_path/name)
    for member in tomllib.loads((ROOT/'pyproject.toml').read_text())['tool']['uv']['workspace']['members']:
        target = tmp_path/member
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/member/'pyproject.toml', target/'pyproject.toml')
    return tmp_path


def test_exact_source_fixtures_match_pins(root):
    assert module.verify(root)


def test_tampered_artifact_fails(root):
    wheel = module.verify(root)[0]
    wheel.write_bytes(wheel.read_bytes() + b'tampered')
    with pytest.raises(ValueError, match='digest'):
        module.verify(root)


@pytest.mark.parametrize('name', ['products/hypermesh/pyproject.toml', 'uv.lock'])
def test_changed_source_requires_matching_artifact(root, name):
    p = root/name
    original = p.read_text()
    if p.name == 'uv.lock':
        record = json.loads((root/'tests_artifacts/dependencies/manifest.json').read_text())['dependencies'][0]
        changed = original.replace(record['dependency_revision'], 'a'*40)
    else:
        changed = original.replace('controlplane-api.git@v0.23.1', 'controlplane-api.git@v0.0.0')
    assert changed != original
    p.write_text(changed)
    with pytest.raises(ValueError, match='dependency'):
        module.verify(root)


def test_missing_artifact_fails(root):
    module.verify(root)[0].unlink()
    with pytest.raises(FileNotFoundError):
        module.verify(root)


@pytest.mark.parametrize('change', ['escape', 'extra', 'version', 'source'])
def test_invalid_manifest_fails(root, change):
    p = root/'tests_artifacts/dependencies/manifest.json'
    record = json.loads(p.read_text())
    if change == 'escape': record['dependencies'][0]['wheel'] = '../escape.whl'
    if change == 'extra': record['dependencies'].append(record['dependencies'][0])
    if change == 'version': record['dependencies'][0]['version'] = '0.24.99'
    if change == 'source': record['dependencies'][0]['artifact_revision'] = 'b'*40
    p.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        module.verify(root)


@pytest.mark.parametrize('distribution, before, after', [
    ('controlplane-core', b'controlplane-api.git', b'controlplane-core.git'),
    ('hypermesh-ticket', b'08a5eecc418499ae57e0f5a5fe1d830b4103aa7b', b'a' * 40),
])
def test_tampered_transitive_source_rejected_even_with_updated_fixture_digest(root, distribution, before, after):
    import hashlib
    import zipfile
    p = root/'tests_artifacts/dependencies/manifest.json'
    manifest = json.loads(p.read_text())
    record = next(r for r in manifest['dependencies'] if r['distribution'] == distribution)
    wheel = p.parent/record['wheel']
    with zipfile.ZipFile(wheel) as z: files = {n:z.read(n) for n in z.namelist()}
    metadata, = [n for n in files if n.endswith('.dist-info/METADATA')]
    assert before in files[metadata]
    files[metadata] = files[metadata].replace(before, after)
    with zipfile.ZipFile(wheel,'w') as z:
        for n,b in files.items(): z.writestr(n,b)
    record['sha256'] = hashlib.sha256(wheel.read_bytes()).hexdigest()
    p.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='dependency'): module.verify(root)


def test_service_tokens_require_tag_and_exact_subdirectory():
    base = 'controlplane-service-tokens @ git+https://github.com/hyperme-sh/controlplane-identity.git@'
    suffix = '#subdirectory=service-tokens'
    assert module.git_requirement(base + 'v0.16.3' + suffix)[0] == 'controlplane-service-tokens'
    for ref in ('a' * 40 + suffix, 'v0.16.3', 'v0.16.3#subdirectory=compatibility'):
        with pytest.raises(ValueError):
            module.git_requirement(base + ref)
