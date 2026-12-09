-- Owner-local peer requests have no renter, lease or payment binding.
CREATE TABLE hypermesh_peer_lease_requests (
    tenant_id varchar(36) NOT NULL,
    public_key varchar(44) NOT NULL,
    idempotency_key uuid NOT NULL,
    request_id uuid NOT NULL UNIQUE,
    terms jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, public_key, idempotency_key),
    FOREIGN KEY (tenant_id, public_key) REFERENCES hypermesh_peers(tenant_id, public_key)
);
ALTER TABLE hypermesh_peer_lease_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_peer_lease_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_peer_lease_requests
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),''))
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),''));
