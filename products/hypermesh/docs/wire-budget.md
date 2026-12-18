# Private wire accounting

Use a distinct PLANE_STORAGE_WIRE_TOKEN for the trusted Storage controller.
The internal HTTPS operations under /api/v1/hypermesh/internal/storage/wire
require this bearer credential. Keep it out of browser and relay clients.

POST reserve with tenant, generation, consumer, reservation (fresh UUIDs for
each new reservation), purpose (turn or mediamtx) and reserved_bytes.
The response echoes these fields with expires_at and now in Unix seconds.
Abandon ambiguous requests. Never retry a charge or refund unused bytes.
POST verify with the same fields plus expires_at. Allow at most the returned
expiry minus database time minus two seconds, bounding the entire round trip
and packet gate installation independently. No operation enables a policy.
