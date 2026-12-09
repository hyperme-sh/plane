import importlib.util
import io
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import owner_legal as legal


def source(tmp_path):
    for folder in ['', *legal.PROJECTS.values()]:
        path = tmp_path/folder
        path.mkdir(parents=True, exist_ok=True)
        for name in legal.NAMES:
            (path/name).write_bytes(('original ' + name).encode())
    return legal.verify_source(tmp_path)


def test_source_owner_notice_must_match(tmp_path):
    source(tmp_path)
    (tmp_path/'products/hypermesh/NOTICE').write_text('changed')
    with pytest.raises(ValueError, match='differs'):
        legal.verify_source(tmp_path)


@pytest.mark.parametrize('suffix', ['.whl', '.tar.gz'])
@pytest.mark.parametrize('change', ['none', 'missing', 'changed'])
def test_archive_legal_bytes_are_required(tmp_path, suffix, change):
    expected = source(tmp_path)
    data = dict(expected)
    if change == 'missing': data.pop('NOTICE')
    if change == 'changed': data['NOTICE'] = b'changed'
    path = tmp_path/('example-0.1' + suffix)
    if suffix == '.whl':
        with zipfile.ZipFile(path, 'w') as bundle:
            for name, value in data.items(): bundle.writestr('example.dist-info/licenses/' + name, value)
    else:
        with tarfile.open(path, 'w:gz') as bundle:
            for name, value in data.items():
                info = tarfile.TarInfo('example-0.1/' + name); info.size = len(value)
                bundle.addfile(info, io.BytesIO(value))
    if change == 'none': legal.verify_archive(path, expected)
    else:
        with pytest.raises(ValueError, match='differs'): legal.verify_archive(path, expected)


def test_missing_owner_archive_is_rejected(tmp_path):
    source(tmp_path)
    with pytest.raises(ValueError, match='Missing owner archive'):
        legal.verify_archives(tmp_path, tmp_path)


def test_installed_and_container_copies_are_both_checked(tmp_path, monkeypatch):
    expected = source(tmp_path)
    files = [Path('example.dist-info/licenses')/name for name in legal.NAMES]
    for path in files:
        (tmp_path/path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path/path).write_bytes(expected[path.name])
    monkeypatch.setattr(legal.importlib.metadata, 'distribution',
        lambda _: SimpleNamespace(files=files, locate_file=lambda p: tmp_path/p))
    bundle = tmp_path/'bundle'
    for package in legal.PROJECTS:
        (bundle/package).mkdir(parents=True)
        for name, data in expected.items(): (bundle/package/name).write_bytes(data)
    legal.verify_installed(tmp_path, bundle)
    (bundle/'hypermesh-service/NOTICE').write_text('changed')
    with pytest.raises(ValueError, match='Container'): legal.verify_installed(tmp_path, bundle)
    (bundle/'hypermesh-service/NOTICE').write_bytes(expected['NOTICE'])
    (tmp_path/files[1]).write_text('changed')
    with pytest.raises(ValueError, match='Installed'): legal.verify_installed(tmp_path, bundle)
