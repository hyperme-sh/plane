-- The gateway replica reports only the timestamp of a completed kernel handshake.
CREATE TABLE gateway_peer_owners (
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    tunnel_id uuid PRIMARY KEY REFERENCES hypermesh_tunnels(id) ON DELETE CASCADE,
    gateway_id uuid NOT NULL,
    peer_public_key varchar(128) NOT NULL,
    replica varchar(64) NOT NULL,
    handshake_epoch bigint NOT NULL
);
ALTER TABLE gateway_peer_owners ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_peer_owners FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON gateway_peer_owners
    USING (tenant_id::text = nullif(current_setting('app.current_tenant_id', true), ''))
    WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id', true), ''));
