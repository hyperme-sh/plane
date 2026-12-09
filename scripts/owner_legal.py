"""Verify unchanged owner legal texts in source, internal builds and containers."""
import argparse
import importlib.metadata
from pathlib import Path
import tarfile
import zipfile

PROJECTS = {
    'hypermesh-service': 'products/hypermesh',
    'host-binding-store': 'products/hypermesh/contracts',
}
NAMES = ('LICENSE', 'NOTICE')


def verify_source(root):
    expected = {name: (root/name).read_bytes() for name in NAMES}
    if not all(value.strip() for value in expected.values()):
        raise ValueError('Empty owner legal text')
    for project in PROJECTS.values():
        for name, data in expected.items():
            if (root/project/name).read_bytes() != data:
                raise ValueError('Owner legal text differs: ' + project + '/' + name)
    return expected


def verify_archive(archive, expected):
    if archive.name.endswith('.whl'):
        with zipfile.ZipFile(archive) as bundle:
            for name, data in expected.items():
                matches = [p for p in bundle.namelist() if p.endswith('.dist-info/licenses/' + name)]
                if len(matches) != 1 or bundle.read(matches[0]) != data:
                    raise ValueError('Wheel owner legal text differs: ' + name)
    else:
        with tarfile.open(archive) as bundle:
            for name, data in expected.items():
                matches = [p for p in bundle.getmembers() if p.isfile()
                           and len(Path(p.name).parts) == 2 and Path(p.name).name == name]
                if len(matches) != 1 or bundle.extractfile(matches[0]).read() != data:
                    raise ValueError('Source archive owner legal text differs: ' + name)


def verify_archives(root, directory):
    expected = verify_source(root)
    for package in PROJECTS:
        archives = [p for p in directory.iterdir() if p.name.endswith(('.whl', '.tar.gz'))
                    and p.name.replace('_', '-').startswith(package + '-')]
        if not archives:
            raise ValueError('Missing owner archive: ' + package)
        for archive in archives:
            verify_archive(archive, expected)


def verify_installed(root, bundle=None):
    expected = verify_source(root)
    for package in PROJECTS:
        dist = importlib.metadata.distribution(package)
        for name, data in expected.items():
            matches = [p for p in dist.files or [] if str(p).endswith('.dist-info/licenses/' + name)]
            if len(matches) != 1 or Path(dist.locate_file(matches[0])).read_bytes() != data:
                raise ValueError('Installed owner legal text differs: ' + package + '/' + name)
            if bundle is not None and (bundle/package/name).read_bytes() != data:
                raise ValueError('Container owner legal text differs: ' + package + '/' + name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['source', 'archives', 'installed'])
    parser.add_argument('source', type=Path)
    parser.add_argument('directory', type=Path, nargs='?')
    parser.add_argument('--bundle', type=Path)
    args = parser.parse_args()
    if args.mode == 'archives':
        if args.directory is None:
            parser.error('archives requires a directory')
        verify_archives(args.source, args.directory)
    elif args.mode == 'installed':
        verify_installed(args.source, args.bundle)
    else:
        verify_source(args.source)
    print('Exact LICENSE and NOTICE checks passed for the service and host-binding packages')
