"""Verify the complete locked private dependency graph without fetching Git."""
import email.parser
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tomllib
import zipfile

def git_requirement(requirement):
    match = re.fullmatch(
        r'(controlplane-[a-z-]+|spanopticon-models|spanopticon-tests|hypermesh-ticket) '
        r'@ git\+https://github.com/hyperme-sh/([a-z-]+)\.git@(v[0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40})(#subdirectory=service-tokens)?',
        requirement,
    )
    if not match:
        raise ValueError('Unsupported Git dependency reference')
    name, repo, revision, subdirectory = match.groups()
    if name == 'controlplane-service-tokens':
        if repo != 'controlplane-identity' or not subdirectory or not revision.startswith('v'):
            raise ValueError('Expected tagged service token package')
    elif subdirectory:
        raise ValueError('Unexpected dependency subdirectory')
    elif repo != {'hypermesh-ticket':'ticket','spanopticon-models':'controlplane-models','spanopticon-tests':'controlplane-tests'}.get(name,name):
        raise ValueError('Unexpected Git dependency owner')
    return name, f'https://github.com/hyperme-sh/{repo}.git', revision


def verify(root, *, neutral=False):
    root = Path(root); directory = root/'tests_artifacts/dependencies'
    records = json.loads((directory/'manifest.json').read_text())['dependencies']
    project = tomllib.loads((root/'pyproject.toml').read_text())
    lock = tomllib.loads((root/'uv.lock').read_text())
    locked = {}
    for entry in lock['package']:
        if 'git' in entry['source']:
            if entry['name'] in locked: raise ValueError('Ambiguous locked dependency')
            locked[entry['name']] = entry
    if not locked or len(records) != len(locked) or {r['distribution'] for r in records} != set(locked):
        raise ValueError('Fixture inventory differs from locked dependencies')
    def references(requirements, *, transitive=False):
        children = set()
        for requirement in requirements:
            if 'git+' not in requirement: continue
            base, separator, marker = requirement.partition(' ; ')
            if separator:
                # This lane admits base requirements only. Explicit private extras
                # are rejected by git_requirement(), so an extra-only edge is inactive.
                if not re.fullmatch(r"extra == (['\"])[a-z0-9-]+\1", marker):
                    raise ValueError('Unsupported conditional dependency')
                continue
            name, repository, revision = git_requirement(base)
            source = locked.get(name, {}).get('source', {}).get('git', '')
            lock_reference, _, lock_commit = source.partition('#')
            if transitive and name == "controlplane-identity":
                for override in project['tool']['uv'].get('override-dependencies', []):
                    if override.startswith(name + " @ "):
                        _, repository, revision = git_requirement(override)
            if revision.startswith('v'):
                query = 'subdirectory=service-tokens&' if name == 'controlplane-service-tokens' else ''
                matches = lock_reference == f'{repository}?{query}rev={revision}'
            else:
                # A wheel can pin the same immutable commit as the version tag.
                matches = (
                    transitive
                    and re.fullmatch(re.escape(repository) + r'\?rev=v[0-9]+\.[0-9]+\.[0-9]+', lock_reference)
                    and lock_commit == revision
                )
            if not matches:
                raise ValueError('Declared dependency differs from locked dependency')
            children.add(name)
        return children
    roots = set()
    for member in project['tool']['uv']['workspace']['members']:
        member_dir = root / member
        if not member_dir.resolve().is_relative_to(root.resolve()):
            raise ValueError('Workspace member escapes root')
        child = tomllib.loads((member_dir/'pyproject.toml').read_text())
        requirements = child['project']['dependencies'] + child.get('dependency-groups', {}).get('dev', [])
        roots |= references(requirements)
    graph, wheels = {}, []
    for record in records:
        name = record['distribution']; revision = record['dependency_revision']
        if not re.fullmatch('[0-9a-f]{40}', revision) or record['artifact_revision'] != revision:
            raise ValueError('Fixture does not match dependency revision')
        if locked[name]['source']['git'].partition('#')[2] != revision or locked[name]['version'] != record['version']:
            raise ValueError('Fixture does not match locked dependency')
        filename = record['wheel']
        if Path(filename).name != filename or not filename.endswith('.whl'):
            raise ValueError('Fixture must stay in its directory')
        wheel = directory/filename
        if not wheel.resolve().is_relative_to(directory.resolve()): raise ValueError('Fixture escapes directory')
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != record['sha256']: raise ValueError('Fixture digest mismatch')
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist(); metadata = [n for n in names if n.endswith('.dist-info/METADATA')]
            if len(names) != len(set(names)) or len(metadata) != 1: raise ValueError('Ambiguous wheel metadata')
            info = email.parser.BytesParser().parsebytes(archive.read(metadata[0]))
            if info.get_all('Name') != [name] or info.get_all('Version') != [record['version']]:
                raise ValueError('Fixture metadata differs from dependency')
            requirements = info.get_all('Requires-Dist', [])
            declared = sorted(item for item in requirements if 'git+' in item)
            if declared != record['declared_git_requirements']:
                raise ValueError('Fixture dependency declarations differ from locked source')
            graph[name] = references(requirements, transitive=True)
        wheels.append(wheel.resolve())
    reached, pending = set(), list(roots)
    while pending:
        name = pending.pop()
        if name not in reached:
            reached.add(name); pending.extend(graph[name])
    if reached != set(locked): raise ValueError('Unreachable private dependency fixture')
    return wheels


if __name__ == '__main__':
    print('\n'.join(str(p) for p in verify(sys.argv[1], neutral=sys.argv[2:] == ['--neutral'])))
