# Browser key enrollment

[Spanopticon Auth](https://github.com/hyperme-sh/auth-service) verifies the
account and key proof. Plane owns the public binding for one s3rch-web
account per tenant. See the [delivery order](https://github.com/hyperme-sh/docs/blob/main/architecture/delivery-shapes.md).

Both POST operations under `/api/v1/hypermesh/internal/auth/sea/` require
a dedicated `PLANE_SEA_ENROLLMENT_TOKEN` and the configured
`SEA_ENROLLMENT_TENANT_ID`. Auth sends the tenant and a domain-separated
digest of the issuer, client and subject. The challenge operation returns a
fresh nonce and the existing public principal, if any. A newer request
supersedes the previous challenge. Complete accepts the nonce and verified
public principal exactly once within two minutes. It never changes an
existing principal. Conflict returns 409. No private key, raw subject,
browser session, recovery secret or third-party token is stored.
