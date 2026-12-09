ALTER TABLE hypermesh_jobs ADD COLUMN certification_policy jsonb;

CREATE TABLE hypermesh_certification_threshold_policies (
    tenant_id uuid NOT NULL,
    profile_sha256 varchar(64) NOT NULL,
    revision varchar(64) NOT NULL,
    profile jsonb NOT NULL,
    limits jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, profile_sha256, revision)
);
ALTER TABLE hypermesh_certification_threshold_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_certification_threshold_policies FORCE ROW LEVEL SECURITY;
CREATE POLICY certification_threshold_tenant_scope ON hypermesh_certification_threshold_policies
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
