CREATE TABLE hypermesh_certification_threshold_suggestions (
    tenant_id uuid NOT NULL,
    cohort_sha256 varchar(64) NOT NULL,
    calculated_at timestamptz NOT NULL,
    suggestion jsonb NOT NULL,
    PRIMARY KEY (tenant_id, cohort_sha256)
);

ALTER TABLE hypermesh_certification_threshold_suggestions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_certification_threshold_suggestions FORCE ROW LEVEL SECURITY;
CREATE POLICY certification_suggestion_tenant_scope ON hypermesh_certification_threshold_suggestions
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
