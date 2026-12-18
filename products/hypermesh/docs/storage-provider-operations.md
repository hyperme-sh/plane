# Storage provider operations

Use private HTTPS at `/api/v1/hypermesh/internal/storage/{tenant}/providers`
with distinct bearer credentials. Storage authenticates the caller and supplies
the verified tenant and actor. Plane locks the active tenant for each change,
writes the audit row in the same transaction and never returns credentials
from mutations. Missing credentials disable the corresponding operation.

| Credential | Operation |
| --- | --- |
| PLANE_STORAGE_ADMIN_TOKEN | GET masked list, POST /configure with the administrator subject in updated_by_user_id, DELETE /{id} with X-Storage-Actor |
| PLANE_STORAGE_READ_TOKEN | GET ?active=true for the private object backend only |
| PLANE_STORAGE_DEPLOY_TOKEN | POST /deploy with normalized Azure settings and optional previous digest as the previous query parameter |

Deployment may create a provider or rotate its key after a successful Storage
probe. It cannot overwrite administrator state or move the namespace. The
response contains changed and sha256. A stale digest returns 409. The provider
body uses the Storage settings DTO without a tenant field.
