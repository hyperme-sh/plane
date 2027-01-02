# Production Gateway registration

For [Plane #3](https://github.com/hyperme-sh/plane/issues/3), a separately authorized
one-shot Plane owner job runs `python -m hypermesh_service.register_gateway`
with the runtime PostgreSQL `DATABASE_URL`, explicit `MARKETPLACE_TENANT_ID`,
`HYPERMESH_DEPLOYMENT_TIER=production`, the same `HYPERMESH_PRIMARY_GATEWAY_ID`
as the running Plane service, and the existing Gateway service secret in
`HYPERMESH_GATEWAY_SERVICE_SECRET`. Supply that secret only to the job.
The normal Plane seed uses that variable for the TEST fixture in non-production
tiers only.

The job creates or reuses the marketplace Gateway row with that declared UUID.
It refuses a credential collision with the TEST fixture row, another nonfixture
identity or a changed secret. A repeat with the same credential preserves the
registered public key. Plane reads current registrations for Gateway requests.
Running production Plane also requires `HYPERMESH_PRODUCTION_WG_ENDPOINT` and
`HYPERMESH_PRODUCTION_WG_OVERLAY` and does not seed the TEST gateway row.
See [HM-009](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md).
