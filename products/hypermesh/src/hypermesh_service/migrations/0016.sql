-- Retain public identities and addresses while removing Plane-held WG secrets.
ALTER TABLE hypermesh_gateways ADD COLUMN wg_public_key varchar(128);
-- The table owner performs the cross-tenant cleanup under this transaction's
-- exclusive DDL locks. Runtime roles retain RLS; FORCE is restored before commit.
ALTER TABLE hypermesh_gateways NO FORCE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_tunnels NO FORCE ROW LEVEL SECURITY;
UPDATE hypermesh_gateways AS g SET wg_public_key = peers.public_key
FROM (
    SELECT tenant_id, assigned_gateway_id, min(server_public_key) AS public_key
    FROM hypermesh_tunnels WHERE status = 'allocated'
    GROUP BY tenant_id, assigned_gateway_id
    HAVING count(DISTINCT server_public_key) = 1
) AS peers
WHERE g.tenant_id = peers.tenant_id AND g.id = peers.assigned_gateway_id;
UPDATE hypermesh_tunnels SET server_private_key = NULL, peer_private_key = NULL;
ALTER TABLE hypermesh_gateways FORCE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_tunnels FORCE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_tunnels ADD CONSTRAINT plane_has_no_wg_private_keys
    CHECK (server_private_key IS NULL AND peer_private_key IS NULL);
