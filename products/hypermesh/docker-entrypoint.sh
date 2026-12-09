#!/bin/sh
set -eu
# Lifespan seed writes devices before the port opens. Apply this image's
# schema first so a new column exists before that write.
/app/.venv/bin/python -m hypermesh_service.schema_startup
exec "$@"
