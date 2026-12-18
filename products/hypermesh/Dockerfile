# syntax=docker/dockerfile:1
FROM python:3.13-alpine AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 /uv /usr/local/bin/uv
WORKDIR /app
RUN apk add --no-cache git ca-certificates
COPY pyproject.toml uv.lock .python-version LICENSE NOTICE ./
COPY products/hypermesh/pyproject.toml products/hypermesh/pyproject.toml
COPY products/hypermesh/LICENSE products/hypermesh/NOTICE products/hypermesh/
COPY products/hypermesh/src products/hypermesh/src
COPY products/hypermesh/contracts/pyproject.toml products/hypermesh/contracts/pyproject.toml
COPY products/hypermesh/contracts/LICENSE products/hypermesh/contracts/NOTICE products/hypermesh/contracts/
COPY products/hypermesh/contracts/src products/hypermesh/contracts/src
COPY scripts/public-dependency-wheels.py /tmp/public-dependency-wheels.py
RUN uv export --frozen --no-dev --package hypermesh-service --no-emit-workspace --output-file /tmp/requirements.txt \
 && python /tmp/public-dependency-wheels.py /tmp/requirements.txt /tmp/public-dependencies \
 && uv venv .venv \
 && UV_HTTP_TIMEOUT=120 uv pip sync --no-build --require-hashes --python .venv/bin/python /tmp/public-dependencies/requirements.txt \
 && uv build --all-packages --out-dir /tmp/owner-dist \
 && uv pip install --no-build --no-deps --python .venv/bin/python /tmp/owner-dist/*.whl
RUN rm -rf /app/.venv/share/jupyter
RUN --network=none .venv/bin/python -c "import hypermesh_service.app"
COPY products/hypermesh/scripts/check-runtime-licenses.py /tmp/check-runtime-licenses.py
RUN --network=none .venv/bin/python /tmp/check-runtime-licenses.py
COPY products/hypermesh/scripts/check-release-transport.py /tmp/check-release-transport.py
RUN --network=none .venv/bin/python /tmp/check-release-transport.py
COPY scripts/owner_legal.py /tmp/owner_legal.py
RUN --network=none .venv/bin/python /tmp/owner_legal.py installed /app
COPY scripts/prepare_notices.py /tmp/prepare_notices.py
COPY .github/workflows/third-party-notices /tmp/third-party-notices
RUN --network=none .venv/bin/python /tmp/prepare_notices.py /notices /tmp/third-party-notices
FROM python:3.13-alpine
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /notices /usr/share/doc/hypermesh-plane/third-party
COPY products/hypermesh/LICENSE products/hypermesh/NOTICE /usr/share/doc/hypermesh-plane/hypermesh-service/
COPY products/hypermesh/contracts/LICENSE products/hypermesh/contracts/NOTICE /usr/share/doc/hypermesh-plane/host-binding-store/
COPY products/hypermesh/src/hypermesh_service/migrations/ /opt/owner-schema/
ENV HYPERMESH_OWNER_SCHEMA_FILE=/opt/owner-schema/0001.sql
COPY products/hypermesh/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh
ARG SOURCE_SHA
ARG BUILT_AT
LABEL org.opencontainers.image.source="https://github.com/hyperme-sh/plane" \
      org.opencontainers.image.revision="${SOURCE_SHA}" \
      io.hypermesh.plane.halo-vulkan-test-fixture="1"
ENV HYPERMESH_SOURCE_SHA=${SOURCE_SHA} HYPERMESH_REVISION=${SOURCE_SHA} GIT_SHA=${SOURCE_SHA} BUILT_AT=${BUILT_AT}
USER 65532:65532
ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["/app/.venv/bin/python", "-m", "hypermesh_service.main"]
