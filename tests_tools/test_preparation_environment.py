import importlib.util
from pathlib import Path
import shutil
import tomllib
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('environment_check', ROOT/'scripts/verify_preparation_environment.py')
check = importlib.util.module_from_spec(spec); spec.loader.exec_module(check)

@pytest.fixture
def root(tmp_path):
    for name in ['pyproject.toml', 'uv.lock']: shutil.copyfile(ROOT/name, tmp_path/name)
    for member in tomllib.loads((ROOT/'pyproject.toml').read_text())['tool']['uv']['workspace']['members']:
        target = tmp_path/member
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/member/'pyproject.toml', target/'pyproject.toml')
    return tmp_path

def test_real_public_metadata_is_fresh(root):
    assert check.verify_lock_metadata(root)

@pytest.mark.parametrize('scope', ['runtime', 'dev'])
def test_stale_public_requirement_rejected(root, scope):
    p = root/'products/hypermesh/pyproject.toml'; s=p.read_text()
    if scope == 'runtime': s=s.replace('dependencies = [', 'dependencies = ["httpx>=999.0.0",', 1)
    else: s=s.replace('dev = [', 'dev = ["pytest>=999.0.0",', 1)
    p.write_text(s)
    with pytest.raises(ValueError, match='locked metadata'): check.verify_lock_metadata(root)

def test_incompatible_transitive_public_requirement_rejected(monkeypatch):
    packages = {'owner':SimpleNamespace(version='1.0', requires=['child>=2']), 'child':SimpleNamespace(version='1.0', requires=[])}
    monkeypatch.setattr(check, 'distribution', packages.__getitem__)
    with pytest.raises(ValueError, match='does not satisfy'): check.verify_installed(['owner'])

def test_requested_extra_is_checked(monkeypatch):
    packages = {'owner':SimpleNamespace(version='1.0', requires=['child>=2; extra == "feature"']), 'child':SimpleNamespace(version='1.0', requires=[])}
    monkeypatch.setattr(check, 'distribution', packages.__getitem__)
    check.verify_installed(['owner'])
    with pytest.raises(ValueError, match='does not satisfy'): check.verify_installed(['owner[feature]'])


@pytest.mark.parametrize('member', ['products/hypermesh', 'products/hypermesh/contracts'])
@pytest.mark.parametrize('scope', ['runtime', 'dev'])
def test_workspace_direct_reference_rejected(root, member, scope):
    path = root/member/'pyproject.toml'
    key = 'dependencies = [' if scope == 'runtime' else 'dev = ['
    assert key in path.read_text()
    path.write_text(path.read_text().replace(
        key, key + '"pytest @ https://example.invalid/pytest-999.whl",', 1))
    with pytest.raises(ValueError, match='non-Git direct reference'):
        check.verify_lock_metadata(root)


def test_locked_direct_reference_rejected():
    with pytest.raises(ValueError, match='non-Git direct reference'):
        check.locked_public_requirements([
            {'name': 'pytest', 'url': 'https://example.invalid/pytest.whl'}])


@pytest.mark.parametrize('requirement', [
    'owner', 'owner[feature]',
])
def test_active_transitive_direct_reference_rejected(monkeypatch, requirement):
    marker = ' ; extra == "feature"' if '[' in requirement else ''
    packages = {
        'owner': SimpleNamespace(version='1.0', requires=[
            'child @ https://example.invalid/child.whl' + marker]),
        'child': SimpleNamespace(version='1.0', requires=[]),
    }
    monkeypatch.setattr(check, 'distribution', packages.__getitem__)
    with pytest.raises(ValueError, match='non-Git direct reference'):
        check.verify_installed([requirement])


def test_inactive_transitive_url_does_not_require_unselected_extra(monkeypatch):
    packages = {'owner': SimpleNamespace(version='1.0', requires=[
        'child @ https://example.invalid/child.whl ; extra == "feature"'])}
    monkeypatch.setattr(check, 'distribution', packages.__getitem__)
    check.verify_installed(['owner'])


def test_stale_workspace_optional_requirement_rejected(root):
    path = root/'products/hypermesh/pyproject.toml'
    text = path.read_text()
    path.write_text(text.replace(
        '[dependency-groups]\ndev = [',
        '[project.optional-dependencies]\nfeature = ["pytest>=999.0.0"]\n\n[dependency-groups]\ndev = [',
        1))
    with pytest.raises(ValueError, match='locked metadata'):
        check.verify_lock_metadata(root)

def test_workspace_members_must_stay_inside_the_checkout(root):
    project = root/'pyproject.toml'
    project.write_text(project.read_text().replace('"products/hypermesh"', '"../other-checkout"', 1))
    with pytest.raises(ValueError, match='escapes preparation root'):
        check.verify_lock_metadata(root)
