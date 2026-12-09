"""Install the immutable baseline and apply verified owner upgrades."""
import argparse
import os
from pathlib import Path
from hypermesh_service.schema_startup import main

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--database-url-file', type=Path, required=True)
    parser.add_argument('--install-test-closure-fences', action='store_true')
    args = parser.parse_args()
    url = args.database_url_file.read_text().strip()
    if args.install_test_closure_fences:
        from sqlalchemy import create_engine
        from controlplane_events.store import normalize_sync_url
        from hypermesh_service.closure_fences import install

        engine = create_engine(normalize_sync_url(url))
        try:
            install(engine)
        finally:
            engine.dispose()
    else:
        os.environ['DATABASE_URL'] = url
        main()
