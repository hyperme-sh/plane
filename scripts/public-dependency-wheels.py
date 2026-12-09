#!/usr/bin/env python3
"""Build locked public Git dependencies using Git transport, without API credentials.

uv's GitHub metadata fast path can fail under anonymous API rate limiting.
Fetch each exact revision with Git, verify it, and build real wheels from those
public bytes. No fixture wheels, credential helpers, branch names or tokens.
"""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import hashlib
from zipfile import ZipFile
from email import message_from_bytes


def prepare(requirements: Path, directory: Path):
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    rewritten = []
    for line in requirements.read_text().splitlines():
        if ' @ git+' not in line:
            rewritten.append(line)
            continue
        match = re.fullmatch(r'([A-Za-z0-9_.-]+)(\[[^\]]+\])? @ git\+(https://github\.com/hyperme-sh/[A-Za-z0-9_.-]+\.git)@([0-9a-f]{40})(?:#subdirectory=([A-Za-z0-9_./-]+))?', line)
        if not match:
            raise ValueError('Public dependency must have a full approved Git revision')
        name, extras, url, revision, subdir = match.groups()
        if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?', name):
            raise ValueError('Invalid public distribution name')
        build = Path(tempfile.mkdtemp(prefix='dependency-', dir=directory))
        checkout = build / 'source'
        checkout.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=checkout, check=True)
        subprocess.run(['git', '-c', 'credential.helper=', 'fetch', '--depth=1', url, revision], cwd=checkout, check=True)
        actual = subprocess.check_output(['git', 'rev-parse', 'FETCH_HEAD'], cwd=checkout, text=True).strip()
        if actual != revision:
            raise ValueError('Public dependency revision mismatch')
        subprocess.run(['git', 'checkout', '--detach', 'FETCH_HEAD'], cwd=checkout, check=True)
        project = (checkout / (subdir or '')).resolve()
        if not project.is_relative_to(checkout.resolve()):
            raise ValueError('Subdirectory escapes dependency checkout')
        dist = build / 'dist'
        subprocess.run(['uv', 'build', '--wheel', '--out-dir', str(dist)], cwd=project, check=True)
        [wheel] = dist.glob('*.whl')
        with ZipFile(wheel) as archive:
            [metadata] = [p for p in archive.namelist() if p.endswith('.dist-info/METADATA')]
            found = message_from_bytes(archive.read(metadata))['Name']
        normalize = lambda value: re.sub(r'[-_.]+', '-', value).lower()
        if normalize(found) != normalize(name):
            raise ValueError('Built dependency distribution mismatch')
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        rewritten.append(f'{name}{extras or ""} @ {wheel.resolve().as_uri()} --hash=sha256:{digest}')
    target = directory / 'requirements.txt'
    target.write_text('\n'.join(rewritten) + '\n')
    return target


if __name__ == '__main__':
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
