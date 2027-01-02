#!/usr/bin/env python3
"""Offline owner-authorized version freeze; no prior release is required."""
import argparse,json,os,pathlib,re,tomllib

def check(root):
    policy=json.loads((root/'.github/version-policy.json').read_text())
    if policy.get('schema') != 1:
        raise ValueError('Unsupported version policy schema')
    for file,expected in policy['versions'].items():
        p=root/file
        data=json.loads(p.read_text()) if p.suffix=='.json' else tomllib.loads(p.read_text())
        actual=data.get('version') if p.suffix=='.json' else data.get('project',data.get('package',{})).get('version')
        if actual!=expected: raise ValueError(f'{file}: version {actual} differs from frozen {expected}; explicit owner authorization required')
        m=re.fullmatch(r'0\.(\d+)\.(\d+)',actual)
        if not m or int(m[1])>=24: raise ValueError(f'{file}: version is outside pre-0.24.0 policy')
    return policy


def check_candidate_version(root: pathlib.Path, requested: str) -> None:
    version = requested.removeprefix("v")
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("Expected an exact release version")

    package = root / "products/hypermesh/pyproject.toml"
    package_version = tomllib.loads(package.read_text(encoding="utf-8"))["project"]["version"]
    if version != package_version:
        raise ValueError("The requested and tagged Plane package versions must agree")


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=pathlib.Path,default=pathlib.Path(__file__).resolve().parents[1])
    parser.add_argument("--candidate-version", help="Check this version against the tagged Plane package")
    args=parser.parse_args()
    if args.candidate_version is None:
        check(args.root)
        print('Local version policy verified.')
    else:
        try:
            check_candidate_version(args.root, args.candidate_version)
        except ValueError as error:
            parser.error(str(error))
        print(f"Plane package matches {args.candidate_version}.")
