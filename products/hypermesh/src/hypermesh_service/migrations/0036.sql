CREATE TABLE hypermesh_fleet_plans (
    tenant_id uuid NOT NULL,
    network varchar(254) NOT NULL,
    id uuid NOT NULL,
    subject varchar(512) NOT NULL,
    owner_id uuid,
    kind varchar(24) NOT NULL,
    terms jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    cancelled_at timestamptz,
    PRIMARY KEY (tenant_id, network, id)
);
CREATE TABLE hypermesh_fleet_targets (
    tenant_id uuid NOT NULL,
    network varchar(254) NOT NULL,
    plan_id uuid NOT NULL,
    device_id uuid NOT NULL,
    owner_id uuid NOT NULL,
    state varchar(24) NOT NULL,
    reason varchar(128),
    next_at timestamptz,
    job_id uuid,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, network, plan_id, device_id)
);
CREATE INDEX ix_hm_fleet_target_device ON hypermesh_fleet_targets (tenant_id, network, device_id, next_at);
CREATE INDEX ix_hm_fleet_target_plan ON hypermesh_fleet_targets (tenant_id, network, plan_id);


ALTER TABLE hypermesh_fleet_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_fleet_plans FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_fleet_plans
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

ALTER TABLE hypermesh_fleet_targets ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_fleet_targets FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_fleet_targets
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
