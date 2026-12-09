# Test plane hypermesh 502

On 2026-09-24, `https://api.test.hyperme.sh` returned 200 for `GET /api/v1/health/`. Keycloak and the portal returned 200. These hypermesh routes returned 502 `{"detail":"upstream unreachable","service":"hypermesh"}`:

- `GET /api/v1/hypermesh/catalog`
- `GET /api/v1/hypermesh/classes`
- `GET /api/v1/hypermesh/nodes`
- `POST /api/v1/hypermesh/agent/heartbeat`
- `GET /api/v1/hypermesh/agent/jobs`

A missing `CPEDGE_HYPERMESH_SERVICE_URL` is 503 `upstream not configured`. The edge is configured with `http://hypermesh-service:8000`. The 502 is the proxy failing to connect. Another service on the same Docker network answered a webhook call. The failure was fast, so nothing was listening on hypermesh-service.

`deploy/test` `46135191` (spanopticon) republished `hypermesh-service`. The 502 remained. That image still persists every device row with `wg_public_key`. The domain model and `persist._sql_row` include the field. `HypermeshDevice` and the alembic revisions did not. `session.merge(HypermeshDevice(**row))` raises `TypeError`. Seed writes the AGX device when the row is missing, `lab` is false, or `enrolled` is false. Lifespan exits before the process listens. `restart: unless-stopped` loops. Edge health does not call hypermesh, and HAProxy expects 200 from `GET /api/v1/health/`, so the public health check stays green while heartbeat is down.

The column is `hypermesh_devices.wg_public_key` (`0036_device_wg_pubkey`), nullable. The hypermesh image runs `alembic upgrade head` before it serves, so the column exists before seed. When `CPEDGE_HYPERMESH_SERVICE_URL` is set, edge health probes `GET {url}/api/v1/hypermesh/catalog` and returns 503 unless that call is 200. HAProxy already checks this health URL. `refresh-test.sh` waits for catalog and classes on the edge loopback and for serial `FYBER-AGX-ORIN-64-001` on `GET /devices`. The copy that runs on the VM is the one Ansible installed; the image changes ship when GHCR advances `deploy/test`.
