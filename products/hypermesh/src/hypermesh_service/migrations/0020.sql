CREATE TABLE hypermesh_trusted_meter (
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    state jsonb NOT NULL CHECK (jsonb_typeof(state)='object'),
    PRIMARY KEY (tenant_id,lease_id),
    FOREIGN KEY (tenant_id,lease_id) REFERENCES hypermesh_leases(tenant_id,id) ON DELETE CASCADE
);
ALTER TABLE hypermesh_trusted_meter ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_trusted_meter FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_trusted_meter
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
