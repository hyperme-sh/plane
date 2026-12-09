"""Self-host configuration upgrades preserve existing credentials."""
import base64
import importlib.util
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('selfhost_config',ROOT/'selfhost/configure.py')
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_existing_install_gets_missing_files_and_preserves_credentials(tmp_path):
    directory=tmp_path/'secrets';directory.mkdir(mode=0o700)
    env=tmp_path/'.env';env.write_bytes(b'POSTGRES_PASSWORD=retained\nHYPERMESH_TICKET_HMAC_KEY=legacy\n')
    token=directory/'authority-token';token.write_bytes(b'unchanged-authority')
    before=(env.read_bytes(),token.read_bytes())
    assert m.configure(tmp_path).startswith('Added missing')
    key=directory/'ticket-signing-key';first=key.read_bytes()
    database = directory / 'authority-database'
    tls = directory / 'postgres-tls'
    generated = [database / 'dsn', database / 'migration-dsn', tls / 'server.crt', tls / 'server.key']
    contents = [path.read_bytes() for path in generated]
    assert len(base64.b64decode(first.strip(),validate=True))==32
    assert key.stat().st_mode & 0o777 == 0o444
    m.configure(tmp_path)
    assert key.read_bytes()==first
    assert [path.read_bytes() for path in generated] == contents
    assert (env.read_bytes(),token.read_bytes())==before


def test_partial_install_is_not_overwritten(tmp_path):
    (tmp_path/'.env').write_text('existing')
    with pytest.raises(ValueError,match='Incomplete'):
        m.configure(tmp_path)
    assert not (tmp_path/'secrets').exists()


def test_partial_authority_bundle_is_not_overwritten(tmp_path):
    m.configure(tmp_path)
    database = tmp_path / 'secrets' / 'authority-database'
    runtime = database / 'dsn'
    original = runtime.read_bytes()
    migration = database / 'migration-dsn'
    migration.unlink()
    with pytest.raises(ValueError, match='Incomplete or unsafe authority-database'):
        m.configure(tmp_path)
    assert runtime.read_bytes() == original
    assert not migration.exists()


def test_fresh_config_has_only_file_signing_and_is_reusable(tmp_path):
    m.configure(tmp_path)
    assert 'TICKET' not in (tmp_path/'.env').read_text()
    before=(tmp_path/'secrets/ticket-signing-key').read_bytes()
    m.configure(tmp_path)
    assert (tmp_path/'secrets/ticket-signing-key').read_bytes()==before
