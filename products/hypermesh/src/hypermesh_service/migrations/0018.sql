ALTER TABLE hypermesh_meter_readings ADD CONSTRAINT uq_meter_scope UNIQUE (tenant_id,lease_id,id);
CREATE TABLE hypermesh_meter_forwards (
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    reading_id uuid PRIMARY KEY,
    command jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    FOREIGN KEY (tenant_id,lease_id,reading_id) REFERENCES hypermesh_meter_readings(tenant_id,lease_id,id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id,lease_id) REFERENCES hypermesh_leases(tenant_id,id) ON DELETE CASCADE
);
CREATE INDEX ix_meter_pending ON hypermesh_meter_forwards(tenant_id,created_at) WHERE sent_at IS NULL;
ALTER TABLE hypermesh_meter_forwards ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_meter_forwards FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_meter_forwards
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
