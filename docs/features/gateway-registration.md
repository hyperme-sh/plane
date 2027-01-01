# Production Gateway registration

For [Plane #3](https://github.com/hyperme-sh/plane/issues/3), a separately authorized
one-shot Plane owner job runs `python -m hypermesh_service.register_gateway`
with the runtime PostgreSQL `DATABASE_URL`, explicit `MARKETPLACE_TENANT_ID`,
`HYPERMESH_DEPLOYMENT_TIER=production` and the existing Gateway service secret
in `HYPERMESH_GATEWAY_SERVICE_SECRET`. Supply that secret only to the job.
The normal Plane seed uses that variable for the TEST fixture.

The job reports the generated UUID for the production primary Gateway binding.
It preserves the TEST row and refuses a credential collision, another nonfixture
identity or a changed secret. A repeat with the same credential preserves the
registered public key. Plane reads current registrations for Gateway requests.
Registration alone does not switch the primary route, allocate tunnels, rotate
credentials or authorize deployment. See [HM-009](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md).
