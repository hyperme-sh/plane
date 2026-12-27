# ACL directory event receipt

[HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
moves the ACL user creation transaction into Plane. The private HTTPS route
`POST /api/v1/hypermesh/internal/acl/user-created` requires the dedicated
`PLANE_ACL_USER_CREATED_TOKEN` bearer. ACL must authenticate the User
delivery before forwarding its unchanged JSON `event_id` and `envelope`.
Send one `X-Tenant-ID` and one `Idempotency-Key` matching the tenant and
directory event UUID. Use the User producer's UUIDv5 over the tenant,
event type and user ID.

For an active tenant, Plane commits an ACL receipt in migration 0057,
the user's profile read rule in 0054 and a deterministic
`acl.policy.updated.v1` notification in the shared outbox together.
The receipt stores a digest of sorted compact JSON to detect conflicting
redelivery without retaining a second copy of the email or display name.
Only acknowledge a committed response matching the input event ID.
A matching replay reports `duplicate: true` and never recreates a revoked
rule. A changed fact under the same ID returns 409.

Keep the credential absent until ACL policy reads and writes use Plane
and notification delivery is ready. This operation alone does not switch
the ACL consumer or activate relay delivery.
