# Existing TEST Host membership

[Startup architecture](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
describes the operator and renter boundary. [Host registration](../../products/hypermesh/docs/host-registration.md)
covers device approval.

Staged User sends POST `/api/v1/hypermesh/internal/user/host-setup` over the
private service network with a dedicated `PLANE_USER_HOST_SETUP_TOKEN`
bearer and one `X-Tenant-ID` matching the marketplace tenant. The JSON body
has exactly `tenant_id`, a fresh nonzero `request_id` UUID and the verified
issuer `subject` as a canonical nonzero UUID string. Only the TEST tier and
TEST issuer support this lookup.

A 200 response carries `Cache-Control: no-store`, the tenant and request IDs
and `membership`. Membership contains `user_id` and `organization_id` only
when the tenant and user are active, the user is undeleted, the operator
binding matches an active organization membership, the user belongs to the
Host group and no current user, subject or group ban applies. Otherwise it
is null. The query uses one tenant-scoped read-only snapshot.

Reject missing or mismatched credentials and tenant scope, malformed input,
database errors and mismatched replies. User checks again at session issuance.
The lookup never provisions accounts, bindings, roles or devices.
