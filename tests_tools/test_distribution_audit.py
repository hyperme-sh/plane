import importlib.util
import io
import json
from pathlib import Path
import tarfile
import sys
sys.path.insert(0, str(Path(__file__).parents[1]/"scripts"))
import pytest

spec=importlib.util.spec_from_file_location('audit',Path(__file__).parents[1]/'scripts/distribution_audit.py')
audit=importlib.util.module_from_spec(spec);spec.loader.exec_module(audit)


def test_current_lock_has_exact_reviewed_git_owners():
    assert len(audit.git_inventory(Path(__file__).parents[1])) == 10


@pytest.mark.parametrize('path,content',[
    ('src/hypermesh_service/.env','x=y'),
    ('src/hypermesh_service/private-rules/policy.py','x=1'),
    ('src/hypermesh_service/hosted_example.py','x=1'),
    ('src/hypermesh_service/x.py','from unreviewed_provider import Charge'),
    ('src/hypermesh_service/x.py','HOST="private-host.'+'ts.net"'),
])
def test_private_content_is_rejected(tmp_path,path,content):
    target=tmp_path/path;target.parent.mkdir(parents=True);target.write_text(content)
    with pytest.raises(ValueError):audit.check_tree(tmp_path,source=True)


def test_root_agents_md_may_point_at_infra_policy_source_of_truth(tmp_path):
    policy = 'https://github.com/FyberLabs/' + 'infra/blob/main/AGENTS.md'
    (tmp_path / 'AGENTS.md').write_text(
        f'See {policy} and https://github.com/hyperme-sh/docs for standing rules.\n'
    )
    audit.check_tree(tmp_path, source=True)


def test_infra_repository_links_elsewhere_are_still_rejected(tmp_path):
    (tmp_path / 'docs' / 'deploy.md').parent.mkdir(parents=True)
    (tmp_path / 'docs' / 'deploy.md').write_text(
        'Use github.com/FyberLabs/' + 'infra/compose\n'
    )
    with pytest.raises(ValueError, match='Private deployment value'):
        audit.check_tree(tmp_path, source=True)


def test_missing_owner_legal_text_is_refused(tmp_path,monkeypatch):
    (tmp_path/'AGENTS.md').write_text('Contributor guidance')
    monkeypatch.setattr(audit,'git_inventory',lambda root:[])
    with pytest.raises(FileNotFoundError):
        audit.source_audit(tmp_path)


def tar_bytes(files):
    buf=io.BytesIO()
    with tarfile.open(fileobj=buf,mode='w') as archive:
        for name,value in files.items():
            info=tarfile.TarInfo(name);info.size=len(value);archive.addfile(info,io.BytesIO(value))
    return buf.getvalue()


def test_each_layer_is_scanned_even_if_later_layer_deletes_file(tmp_path):
    archive=tmp_path/'image.tar'
    archive.write_bytes(tar_bytes({'manifest.json':json.dumps([{'Config':'config.json','Layers':['a.tar','b.tar']}]).encode(),
        'config.json':b'{"config":{"User":"65532:65532"}}',
        'a.tar':tar_bytes({'app/.env':b'test-only=value'}),
        'b.tar':tar_bytes({'app/.wh..env':b''})}))
    root=tmp_path/'layers';audit.unpack_image(archive,root)
    with pytest.raises(ValueError):audit.check_tree(root/'0'/'app')


def test_unpack_requires_a_new_output_directory(tmp_path):
    with pytest.raises(FileExistsError):
        audit.unpack_image(tmp_path/'unused.tar', tmp_path)


def test_layer_traversal_is_rejected(tmp_path):
    archive=tmp_path/'image.tar'
    archive.write_bytes(tar_bytes({'manifest.json':b'[{"Config":"c","Layers":["a"]}]',
        'c':b'{"config":{"User":"65532:65532"}}','a':tar_bytes({'../outside':b'bad'})}))
    with pytest.raises(ValueError,match='Unsafe'):audit.unpack_image(archive,tmp_path/'layers')


def test_plain_dpkg_record_keeps_its_bytes_for_secret_scanning(tmp_path):
    path=tmp_path/'builtins.7.gz';path.write_bytes(b'plain alternatives metadata')
    audit.normalize_scan_names(tmp_path)
    assert (tmp_path/'builtins.7.gz.scan-text').read_bytes()==b'plain alternatives metadata'
    compressed=tmp_path/'real.gz';compressed.write_bytes(b'\x1f\x8brest')
    audit.normalize_scan_names(tmp_path)
    assert compressed.is_file()


def test_runtime_image_bytes_must_match_committed_source(tmp_path,monkeypatch):
    from types import SimpleNamespace
    source=tmp_path/'src';installed=tmp_path/'installed'
    (source/'hypermesh_service').mkdir(parents=True);installed.mkdir()
    (source/'hypermesh_service/app.py').write_text('x=1')
    (installed/'app.py').write_text('x=1')
    monkeypatch.setattr(audit.importlib.metadata,'distribution',lambda name:SimpleNamespace(locate_file=lambda path:installed))
    audit.verify_runtime_source(source)
    (installed/'app.py').write_text('x=2')
    with pytest.raises(ValueError,match='differs'):audit.verify_runtime_source(source)


def test_python_bom_does_not_bypass_private_import_scan(tmp_path):
    module=tmp_path/'module.py'
    module.write_bytes(b'\xef\xbb\xbfimport os\n')
    audit.check_tree(tmp_path,source=True)
    module.write_bytes(b'\xef\xbb\xbfimport unreviewed_provider\n')
    with pytest.raises(ValueError):audit.check_tree(tmp_path,source=True)


@pytest.mark.parametrize('change', ['none', 'version', 'bytes'])
def test_notice_bundle_matches_installed_versions_and_copied_bytes(tmp_path, change):
    import hashlib
    folder=tmp_path/'third-party/example';folder.mkdir(parents=True)
    data=b'original terms';(folder/'LICENSE').write_bytes(data)
    (folder.parent/'index.json').write_text(json.dumps([{'name':'example','version':'1.0',
        'texts':{'installed/LICENSE':{'file':'LICENSE','sha256':hashlib.sha256(data).hexdigest()}}}]))
    installed=[{'name':'example','version':'2.0' if change=='version' else '1.0'}]
    if change=='bytes':(folder/'LICENSE').write_bytes(b'changed')
    if change=='none':audit.verify_notice_bundle(tmp_path,installed)
    else:
        with pytest.raises(ValueError):audit.verify_notice_bundle(tmp_path,installed)
