# Phone mesh bootstrap

`POST /api/v1/hypermesh/client-machines/mesh` accepts the existing interactive
owner session and a body with `device_id`, `request_id`, and the native machine
`access_token`. The token stays in the native client and is never an app UI
argument. Plane hashes it before requesting AIuditor's phone-specific grant.

Plane reads the WireGuard public key from the enrollment record. It checks
current owner membership, bans and bound enrollment before authorization, after
authorization, and after Gateway provisioning. A phone cannot choose a public
key, address, gateway, route, or Conductor origin through this request.

`HYPERMESH_PHONE_GATEWAY` is a private JSON configuration with `gateway_id`,
an HTTPS `origin`, and a dedicated `token` of at least 32 characters. That token
must match Gateway's phone-plane credential. The selected enrollment authority
must support AIuditor's `client-mesh-grant` contract, and Gateway must verify
grants with that same authority. Missing configuration returns unavailable;
existing enrollment and prompt admission continue working.

The server grant is passed only between Plane, AIuditor and Gateway. Plane
returns only the bound public phone configuration: identity IDs, phone/server
public keys, assigned /32 address, WireGuard endpoint, the Conductor /32 route,
HTTPS Conductor origin and absolute expiry. Extra server response fields never
pass through. Native clients must refresh authorization before expiry and stop
reporting a connected tunnel when refresh is unavailable.

A rejected or uncertain provisioning response triggers best-effort peer removal
scoped to that attempt's grant, preserving any newer successful peer. Expiry is
checked again after the final awaited owner lookup.
Enrollment revocation first persists local refusal, then retires the AIuditor
identity and requests immediate Gateway removal even if the authority call fails.
If Gateway cannot be reached, its kernel deadline still bounds existing access
to the original short grant. No later grant may be issued for the revoked phone.

This does not send application prompts to Gateway. Those still go through
Conductor's AIuditor-gated ingress. TEST services use their moving channels;
unavailable new capabilities fail closed during patch rollout. Unit contracts
mock storage, ownership, authority and Gateway; no peer is applied by tests.
