# Marketplace listings

[Startup consumers](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md) ·
[Roadmap](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md) · [Consumer](https://github.com/hyperme-sh/marketplace-service/issues/12)

Marketplace authenticates the person and authorizes creation before calling
`/api/v1/hypermesh/internal/marketplace/{tenant}/listings` with its dedicated
[listing grant](listing-grants.md) and matching canonical `X-Tenant-ID`. The
FastAPI OpenAPI schema describes POST, collection GET and GET by listing UUID.
The service supplies the verified seller UUID. A repeated operation UUID for
that seller and tenant returns the original listing or 409 on different facts.
Tenant-only reads follow Marketplace's existing listing visibility contract.

Migration 0069 enables forced RLS. Creation writes a listing and one
listing.created.v1 event atomically. Set HYPERMESH_EVENTS_INGEST_URL and
MARKETPLACE_EVENTS_PRODUCER_TOKEN on Plane for delivery as marketplace-service.
Without the producer binding events stay queued. Purchase, usage, accounting
and listing mutations beyond create are separate work under Plane #51.
