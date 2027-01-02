"""Rebuild internal dependency fixtures from the exact locked public sources."""
import email.parser
import zipfile
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def refresh():
    directory = ROOT / 'tests_artifacts/dependencies'
    directory.mkdir(parents=True, exist_ok=True)
    records = []
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        for package in tomllib.loads((ROOT / 'uv.lock').read_text())['package']:
            source = package['source'].get('git')
            if not source:
                continue
            url = urlsplit(source)
            revision = url.fragment
            if url.scheme != 'https' or url.netloc != 'github.com' or not url.path.startswith('/hyperme-sh/'):
                raise ValueError('Only public owner HTTPS sources are supported')
            if len(revision) != 40 or any(c not in '0123456789abcdef' for c in revision):
                raise ValueError('Expected exact source revision')
            repo = scratch / package['name']
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            remote = f'https://github.com{url.path}'
            subprocess.run(['git', '-C', str(repo), 'fetch', '-q', '--depth=1', remote, revision], check=True)
            actual = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'FETCH_HEAD'], text=True).strip()
            if actual != revision:
                raise ValueError('Fetched revision differs from lock')
            archive = repo / 'source.tar'
            subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar', f'--output={archive}', revision], check=True)
            tree = repo / 'tree'
            with tarfile.open(archive) as bundle:
                bundle.extractall(tree, filter='data')
            subdir = parse_qs(url.query).get('subdirectory', [''])[0]
            project = (tree / subdir).resolve()
            if not project.is_relative_to(tree.resolve()):
                raise ValueError('Source subdirectory escapes checkout')
            output = repo / 'dist'
            subprocess.run(['uv', 'build', '--wheel', '--no-sources', str(project), '--out-dir', str(output)], check=True)
            wheel, = output.glob('*.whl')
            data = wheel.read_bytes()
            (directory / wheel.name).write_bytes(data)
            with zipfile.ZipFile(wheel) as wheel_zip:
                metadata, = [n for n in wheel_zip.namelist() if n.endswith('.dist-info/METADATA')]
                info = email.parser.BytesParser().parsebytes(wheel_zip.read(metadata))
            records.append({
                'declared_git_requirements': sorted(
                    item for item in info.get_all('Requires-Dist', []) if 'git+' in item
                ),
                'distribution': package['name'], 'version': package['version'],
                'dependency_revision': revision, 'artifact_revision': revision,
                'wheel': wheel.name, 'sha256': hashlib.sha256(data).hexdigest(),
                'source_url': remote.removesuffix('.git') + '/tree/' + revision,
                'source_archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
                'source_tree': subprocess.check_output(['git', '-C', str(repo), 'rev-parse', revision + '^{tree}'], text=True).strip(),
                'delivery': 'local_build_from_exact_clean_git_revision',
                'qualification': 'Internal exact-source fixture; no publication or stable acceptance',
                'build_command': 'uv build --wheel <exact clean pinned git archive>',
            })
    expected = {record['wheel'] for record in records}
    for old in directory.glob('*.whl'):
        if old.name not in expected:
            old.unlink()
    (directory / 'manifest.json').write_text(json.dumps({'schema_version': 1, 'dependencies': records}, indent=2) + '\n')


if __name__ == '__main__':
    refresh()
