-- Named readings are additive; existing usage counters remain unchanged.
ALTER TABLE hypermesh_leases ADD CONSTRAINT uq_hm_leases_tenant_id UNIQUE (tenant_id,id);
CREATE TABLE hypermesh_meter_readings (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    meter text NOT NULL CHECK (meter IN ('wall_time','capacity_block','token_digest_count','prompt_digest_count')),
    quantity bigint NOT NULL CHECK (quantity >= 0),
    batch_id varchar(128) NOT NULL CHECK (batch_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$'),
    created_at timestamptz NOT NULL,
    FOREIGN KEY (tenant_id,lease_id) REFERENCES hypermesh_leases(tenant_id,id) ON DELETE CASCADE,
    UNIQUE (tenant_id,lease_id,meter,batch_id)
);
ALTER TABLE hypermesh_meter_readings ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_meter_readings FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_meter_readings
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
