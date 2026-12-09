-- Additive peer declarations and explicit owner grants; no default capability.
CREATE TABLE hypermesh_peers (
    tenant_id varchar(36) NOT NULL,
    public_key varchar(44) NOT NULL,
    url varchar(2048) NOT NULL,
    compatibility jsonb NOT NULL,
    state varchar(16) NOT NULL DEFAULT 'declared' CHECK (state IN ('declared','disabled')),
    last_handshake_at timestamptz,
    last_capabilities jsonb,
    last_refusal varchar(32),
    PRIMARY KEY (tenant_id,public_key)
);
CREATE TABLE hypermesh_peer_grants (
    tenant_id varchar(36) NOT NULL,
    public_key varchar(44) NOT NULL,
    capability varchar(64) NOT NULL,
    expires_at timestamptz NOT NULL,
    creator varchar(128) NOT NULL,
    PRIMARY KEY (tenant_id,public_key,capability),
    FOREIGN KEY (tenant_id,public_key) REFERENCES hypermesh_peers(tenant_id,public_key)
);
ALTER TABLE hypermesh_peers ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_peers FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_peers
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),''))
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),''));
ALTER TABLE hypermesh_peer_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_peer_grants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_peer_grants
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),''))
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),''));
