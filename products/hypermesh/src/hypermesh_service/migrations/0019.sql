CREATE TABLE hypermesh_meter_admissions (
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    batch_id varchar(128) NOT NULL,
    gateway_id uuid NOT NULL,
    meters jsonb NOT NULL CHECK (jsonb_typeof(meters)='array'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id,lease_id,batch_id),
    FOREIGN KEY (tenant_id,lease_id) REFERENCES hypermesh_leases(tenant_id,id) ON DELETE CASCADE
);
ALTER TABLE hypermesh_meter_admissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_meter_admissions FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_meter_admissions
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
