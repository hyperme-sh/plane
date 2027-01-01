-- Durable closure survives key erasure. Serialize inserts with owner revocation.
CREATE TABLE api_key_owner_closures (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    subject text NOT NULL,
    closed_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, subject)
);
ALTER TABLE api_key_owner_closures ENABLE ROW LEVEL SECURITY;
ALTER TABLE api_key_owner_closures FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON api_key_owner_closures
    USING (tenant_id::text = current_setting('app.current_tenant_id', true))
    WITH CHECK (tenant_id::text = current_setting('app.current_tenant_id', true));

CREATE INDEX api_keys_owner_inventory ON api_keys (tenant_id, created_by_sub, id);
