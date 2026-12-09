"""Bind declared owner distributions in a deterministic, inspectable preparation archive."""
import argparse
import email.parser
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import zipfile

# The uv workspace members Plane builds. controlplane-accounting is a pinned Git
# dependency of hypermesh-service, not a Plane-built owner distribution.
PACKAGES = {'hypermesh-service': 'hypermesh_service', 'host-binding-store': 'host_binding_store'}


def wheel_snapshot(raw, distribution):
    package = PACKAGES[distribution]
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or any('..' in PurePosixPath(n).parts or n.startswith('/') for n in names):
            raise ValueError('Unsafe or duplicate wheel member')
        metadata = [n for n in names if re.fullmatch(re.escape(package) + r'-[^/]+\.dist-info/METADATA', n)]
        if len(metadata) != 1:
            raise ValueError('Expected owner distribution metadata')
        info = email.parser.BytesParser().parsebytes(archive.read(metadata[0]))
        versions = info.get_all('Version', [])
        if info.get_all('Name') != [distribution] or len(versions) != 1:
            raise ValueError('Ambiguous owner identity')
        version = versions[0]
        prefix = f'{package}-{version}.dist-info/'
        if not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', version) or metadata[0] != prefix+'METADATA':
            raise ValueError('Invalid owner version')
        runtime = [n for n in names if not n.startswith(prefix)]
        if package+'/__init__.py' not in runtime or any(not n.startswith(package+'/') for n in runtime):
            raise ValueError('Incomplete or unexpected owner runtime')
        if archive.testzip() is not None:
            raise ValueError("Corrupt owner wheel content")
        return version, hashlib.sha256(raw).hexdigest()


def inspect(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or len(names) != len(PACKAGES):
            raise ValueError('Owner archive requires one wheel for each declared owner package')
        wheels, versions = {}, {}
        for distribution, package in PACKAGES.items():
            matches = [n for n in names if re.fullmatch(re.escape(package)+r'-[^/]+-py3-none-any\.whl', n)]
            if len(matches) != 1:
                raise ValueError('Missing or ambiguous owner wheel')
            version, wheel_digest = wheel_snapshot(archive.read(matches[0]), distribution)
            if matches[0] != f'{package}-{version}-py3-none-any.whl':
                raise ValueError('Wheel filename differs from metadata')
            versions[distribution] = version
            wheels[distribution] = wheel_digest
    return {'schema_version': 1, 'versions': versions, 'wheel_sha256': wheels,
            'artifact_sha256': hashlib.sha256(raw).hexdigest()}


def build(directory):
    directory = Path(directory)
    wheels = sorted(directory.glob('*.whl'))
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as archive:
        for wheel in wheels:
            member = zipfile.ZipInfo(wheel.name, date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            archive.writestr(member, wheel.read_bytes())
    raw = output.getvalue()
    inspect(raw)
    path = directory / "hypermesh-plane.owner.zip"
    path.write_bytes(raw)
    return path


def export(path, directory):
    evidence = inspect(Path(path).read_bytes())
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    (directory/'evidence.json').write_text(json.dumps(evidence, sort_keys=True, indent=2)+'\n')


def check_wheel(wheel, expected_version):
    version, digest = wheel_snapshot(Path(wheel).read_bytes(), 'hypermesh-service')
    if version != expected_version.removeprefix('v'):
        raise ValueError("The tagged package version differs from the built wheel")
    return digest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    create = sub.add_parser('build'); create.add_argument('directory')
    read = sub.add_parser('export'); read.add_argument('archive'); read.add_argument('directory')
    check = sub.add_parser('check-wheel')
    check.add_argument('wheel'); check.add_argument('version')
    args = parser.parse_args()
    if args.command == 'build':
        print(build(args.directory))
    elif args.command == 'export':
        export(args.archive, args.directory)
    else:
        print(check_wheel(args.wheel, args.version))
