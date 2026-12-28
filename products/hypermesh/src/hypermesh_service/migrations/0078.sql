CREATE TABLE aiuditor_host_state (
    tenant_id uuid NOT NULL,
    device_id uuid NOT NULL,
    registration_id uuid NOT NULL,
    revision bigint NOT NULL DEFAULT 1,
    revoked boolean NOT NULL DEFAULT false,
    state jsonb NOT NULL,
    PRIMARY KEY (tenant_id, device_id)
);
ALTER TABLE aiuditor_host_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE aiuditor_host_state FORCE ROW LEVEL SECURITY;
CREATE POLICY machine_tenant ON aiuditor_host_state
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
    WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
