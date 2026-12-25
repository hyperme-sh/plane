-- Each row holds one complete five-minute observation across all endpoints.
CREATE TABLE status_probe_batches (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    slot bigint NOT NULL,
    observed_at timestamptz NOT NULL,
    probes jsonb NOT NULL CHECK (jsonb_typeof(probes) = 'object'),
    PRIMARY KEY (tenant_id, slot)
);
ALTER TABLE status_probe_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE status_probe_batches FORCE ROW LEVEL SECURITY;
CREATE POLICY status_probe_tenant ON status_probe_batches
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
