import importlib.util
import io
import hashlib
from pathlib import Path
import zipfile

import pytest
import tomllib

spec = importlib.util.spec_from_file_location('owner', Path(__file__).resolve().parents[1]/'scripts/owner_artifact.py')
owner = importlib.util.module_from_spec(spec); spec.loader.exec_module(owner)


def wheel(directory, distribution, version='0.1.0', runtime=b'pass\n'):
    package = owner.PACKAGES[distribution]
    path = directory/f'{package}-{version}-py3-none-any.whl'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr(f'{package}/__init__.py', runtime)
        z.writestr(f'{package}-{version}.dist-info/METADATA', f'Name: {distribution}\nVersion: {version}\n')
    return path


def pair(directory):
    for distribution in owner.PACKAGES:
        wheel(directory, distribution)


def test_exact_bytes_are_deterministic_and_both_runtimes_covered(tmp_path):
    pair(tmp_path)
    first = owner.build(tmp_path).read_bytes()
    assert owner.build(tmp_path).read_bytes() == first
    evidence = owner.inspect(first)
    wheel(tmp_path, 'host-binding-store', runtime=b'changed\n')
    different = owner.inspect(owner.build(tmp_path).read_bytes())
    assert evidence['wheel_sha256']['host-binding-store'] != different['wheel_sha256']['host-binding-store']
    assert evidence['artifact_sha256'] != different['artifact_sha256']


@pytest.mark.parametrize('case', ['missing', 'extra', 'filename', 'identity', 'unsafe', 'duplicate'])
def test_invalid_owner_bundle_rejected(tmp_path, case):
    pair(tmp_path)
    if case == 'missing': next(tmp_path.glob('hypermesh_service*')).unlink()
    elif case == 'extra': (tmp_path/'extra.whl').write_bytes(b'bad')
    elif case == 'filename': next(tmp_path.glob('hypermesh_service*')).rename(tmp_path/'hypermesh_service-0.24.0-py3-none-any.whl')
    else:
        path = next(tmp_path.glob('hypermesh_service*'))
        with zipfile.ZipFile(path, 'a') as z:
            if case == 'identity': z.writestr('hypermesh_service-0.1.0.dist-info/METADATA', 'Name: wrong\nVersion: 0.1.0\n')
            elif case == 'unsafe': z.writestr('hypermesh_service/../escape', b'bad')
            else: z.writestr('hypermesh_service/__init__.py', b'bad')
    with pytest.raises(ValueError): owner.build(tmp_path)


def test_outer_duplicate_rejected(tmp_path):
    pair(tmp_path)
    path = owner.build(tmp_path)
    with zipfile.ZipFile(path, 'a') as z:
        z.writestr(z.namelist()[0], b'bad')
    with pytest.raises(ValueError): owner.inspect(path.read_bytes())


def test_preparation_records_each_owner_version_without_claiming_alignment(tmp_path):
    wheel(tmp_path, 'hypermesh-service', '0.2.0')
    wheel(tmp_path, 'host-binding-store', '0.1.0')
    evidence = owner.inspect(owner.build(tmp_path).read_bytes())
    assert evidence['versions'] == {'hypermesh-service':'0.2.0', 'host-binding-store':'0.1.0'}
    assert set(evidence['wheel_sha256']) == set(owner.PACKAGES)


def test_release_candidate_requires_exact_plane_wheel(tmp_path):
    plane = wheel(tmp_path, 'hypermesh-service', '0.2.0')
    assert owner.check_wheel(plane, 'v0.2.0') == hashlib.sha256(plane.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='version differs'):
        owner.check_wheel(plane, 'v0.2.1')


def test_declared_owner_packages_are_the_built_workspace_members():
    root = Path(__file__).resolve().parents[1]
    members = tomllib.loads((root/'pyproject.toml').read_text())['tool']['uv']['workspace']['members']
    names = {tomllib.loads((root/member/'pyproject.toml').read_text())['project']['name'] for member in members}
    assert set(owner.PACKAGES) == names


def test_dependency_wheel_is_not_an_owner_package(tmp_path):
    pair(tmp_path)
    archive = tmp_path/'controlplane_accounting-0.6.0-py3-none-any.whl'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('controlplane_accounting/__init__.py', b'pass\n')
        z.writestr('controlplane_accounting-0.6.0.dist-info/METADATA', 'Name: controlplane-accounting\nVersion: 0.6.0\n')
    with pytest.raises(ValueError, match='one wheel for each declared owner package'):
        owner.build(tmp_path)
