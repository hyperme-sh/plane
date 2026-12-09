# Local self-use stack

This stack builds the Apache core plane and starts it alongside the
[public contract authority](https://github.com/hyperme-sh/contract-authority)
on the authority's published `runtime:test` channel. Both use PostgreSQL.
Setup needs Docker Compose, Python 3, OpenSSL 3, an authenticated GitHub CLI
with `gh attestation verify`, and access to public Git, PyPI, and image registries.

```sh
python3 selfhost/configure.py
python3 selfhost/start.py
```

Configuration creates local credentials and a PostgreSQL server certificate for
the Compose hostname `postgres`. Rerunning it adds missing secret bundles and
preserves existing credentials. Keep `.env` and `secrets/` private. Plane binds
to `127.0.0.1:18080`. Use `PLANE_PORT` to choose another loopback port.

Bootstrap applies the public platform, event and Hypermesh owner schemas and
provisions a separate `contract_authority` database. The authority's one-shot
migration uses its own login. The serving role can read and insert signed
records. Docker secrets deliver each role's database URL and the certificate
for verifying the server hostname. The authority accepts the local service
token for verified self-use requests. Private checkout keeps its existing owner.

The startup command pulls `runtime:test` and verifies its build attestation
against the contract authority's main publishing workflow. A mismatch or
failed verification stops startup before Compose mounts the migration secret.
Both authority containers use the same verified local image. Run the startup
command again to refresh the channel. It prints the verified image digest.
Before the generated PostgreSQL certificate expires, stop the stack, move the
`secrets/postgres-tls` directory aside, run `configure.py` and start the stack
with the new certificate.

A restart preserves all named volumes:

```sh
docker compose -f selfhost/compose.yaml restart
```

Back up both PostgreSQL databases and the enrollment marker together. Preserve
the existing volumes during maintenance.

Before switching an existing installation from the file-backed authority,
stop new self-use fulfillment and allow the original one-hour contracts to
expire. Keep the old volume until the transition is verified. If any contract
must be carried over before it expires, follow the owner's
[documented import procedure](https://github.com/hyperme-sh/contract-authority#readme)
after the database migration and before accepting new fulfillment.

## Acceptance boundary

The durable control-plane stack and real authority HTTP/restart qualification
are separate from a complete host workload. Enrollment, actual hardware
certification, gateway WireGuard routing, a real model response and authenticated
lease stop still require an eligible test host and the corresponding public
identity/gateway services. This directory does not seed fake hosts, fabricate
certification, silently bypass tenant authorization, or claim that a healthy
container is complete end-to-end acceptance. See `docs/public-core-boundary.md`.
