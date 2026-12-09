#!/usr/bin/env python3
"""Generate local credentials without replacing existing credentials."""
import base64
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory


def authority_database(directory):
    for name, role in (('dsn', 'authority_runtime'), ('migration-dsn', 'authority_migration')):
        password = secrets.token_urlsafe(36)
        path = directory / name
        path.write_text(
            f'postgresql://{role}:{password}@postgres:5432/contract_authority'
            '?sslmode=verify-full&sslrootcert=/run/secrets/postgres-tls-cert\n'
        )
        path.chmod(0o444)


def postgres_tls(directory):
    certificate = directory / 'server.crt'
    private_key = directory / 'server.key'
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-noenc', '-days', '825',
        '-subj', '/CN=postgres', '-addext', 'subjectAltName=DNS:postgres',
        '-addext', 'basicConstraints=critical,CA:FALSE',
        '-addext', 'extendedKeyUsage=serverAuth',
        '-keyout', private_key, '-out', certificate,
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    certificate.chmod(0o444)
    private_key.chmod(0o400)


def ensure_bundle(directory, files, generate):
    if directory.exists() or directory.is_symlink():
        if (directory.is_symlink() or not directory.is_dir()
                or directory.stat().st_mode & 0o077
                or any(path.is_symlink() or not path.is_file()
                       for path in (directory / name for name in files))):
            raise ValueError(f'Incomplete or unsafe {directory.name} configuration')
        return False
    with TemporaryDirectory(dir=directory.parent) as temporary:
        bundle = Path(temporary) / directory.name
        bundle.mkdir(mode=0o700)
        generate(bundle)
        bundle.rename(directory)
    return True


def ensure_authority_files(directory):
    database = ensure_bundle(directory / 'authority-database', ('dsn', 'migration-dsn'), authority_database)
    tls = ensure_bundle(directory / 'postgres-tls', ('server.crt', 'server.key'), postgres_tls)
    return database or tls


def signing_file(directory):
    path = directory/'ticket-signing-key'
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise ValueError('Unsafe existing ticket signing file')
        with path.open('rb') as stream:
            raw = stream.read(257)
        if len(raw) > 256 or len(base64.b64decode(raw.strip(), validate=True)) != 32:
            raise ValueError('Invalid existing ticket signing file; no credentials changed')
        return False
    fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd,'wb') as output:
        output.write(base64.b64encode(secrets.token_bytes(32))+b'\n')
        output.flush()
        os.fsync(output.fileno())
    path.chmod(0o444)
    return True


def _configure(root):
    directory = root/'secrets'
    env = root/'.env'
    if env.exists() or directory.exists() or env.is_symlink() or directory.is_symlink():
        if (env.is_symlink() or not env.is_file() or directory.is_symlink()
                or not directory.is_dir() or directory.stat().st_mode & 0o077
                or (directory/'authority-token').is_symlink()
                or not (directory/'authority-token').is_file()):
            raise ValueError('Incomplete or unsafe existing configuration; no credentials changed')
        added_signing = signing_file(directory)
        added_authority = ensure_authority_files(directory)
        if added_signing or added_authority:
            return 'Added missing local secrets; existing credentials retained'
        return 'Existing local configuration retained'
    directory.mkdir(mode=0o700)
    (directory/'authority-token').write_text(secrets.token_urlsafe(48)+'\n')
    (directory/'authority-token').chmod(0o444)
    signing_file(directory)
    password, runtime = secrets.token_urlsafe(36), secrets.token_urlsafe(36)
    env.write_text(f'POSTGRES_PASSWORD={password}\nRUNTIME_DB_PASSWORD={runtime}\n')
    ensure_authority_files(directory)
    return 'Generated local configuration. No Hypermesh organization credentials are required.'


def configure(root):
    previous = os.umask(0o077)
    try:
        return _configure(root)
    finally:
        os.umask(previous)


if __name__ == '__main__':
    print(configure(Path(__file__).resolve().parent))
