"""Reject provider-specific symbols on the declared open runtime surface.

Pass one or more runtime/package paths explicitly; missing inputs fail closed.
Scan code, schemas, templates and dependency metadata, not prose or test evidence.
The caller must enumerate its complete shipped surface (including generated SDKs).
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path
import re

# Import roots reviewed for the two distributable Plane packages.
REVIEWED_IMPORTS = frozenset("""
api asyncpg azure controlplane_accounting controlplane_api controlplane_db
controlplane_events controlplane_identity controlplane_service_tokens controlplane_tenancy cryptography eth_account eth_utils
fastapi host_binding_store httpx hypermesh_service hypermesh_ticket jwt
prometheus_client psycopg pydantic spanopticon_models sqlalchemy starlette uvicorn
""".split())
PROVIDER_ID = re.compile(r'\b[a-z0-9]+_(?:payment_intent|checkout_session|customer|subscription)_id\b', re.I)


def unreviewed_imports(path):
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules = [entry.name for entry in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            modules = [node.module]
        else:
            continue
        for name in modules:
            root = name.split(".")[0]
            if root not in sys.stdlib_module_names and root not in REVIEWED_IMPORTS:
                yield node.lineno, root

EXTENSIONS = {'.py','.pyi','.go','.rs','.js','.jsx','.ts','.tsx','.proto','.sql',
              '.json','.yaml','.yml','.toml','.jinja','.j2','.h','.hpp','.c','.cpp',
              '.kt','.kts','.java','.swift','.cs','.mod','.sum'}


def violations(paths):
    found = []
    for root in paths:
        if not root.exists():
            raise ValueError(f'missing open surface: {root}')
        files = [root] if root.is_file() else sorted(root.rglob('*'))
        for path in files:
            if not path.is_file() or path.suffix not in EXTENSIONS:
                continue
            if path.suffix == '.py':
                for line, name in unreviewed_imports(path):
                    found.append(f'{path}:{line}: unreviewed import {name}')
            for line, value in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
                if PROVIDER_ID.search(value):
                    found.append(f'{path}:{line}: provider-specific symbol in open surface')
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='+', type=Path)
    args = parser.parse_args()
    try:
        failures = violations(args.paths)
    except (ValueError, OSError, UnicodeError) as exc:
        parser.exit(2, str(exc) + '\n')
    if failures:
        parser.exit(1, '\n'.join(failures) + '\n')


if __name__ == '__main__':
    main()
