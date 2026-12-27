-- Additive owner schema. Apply before enabling neutral accounting.
CREATE TABLE IF NOT EXISTS ai_accounting_requests (
 tenant_id text NOT NULL, subject_id text NOT NULL, request_id uuid NOT NULL,
 state jsonb NOT NULL, PRIMARY KEY (tenant_id, subject_id, request_id)
);
ALTER TABLE ai_accounting_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_accounting_requests FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='ai_accounting_requests'::regclass AND polname='request_scope') THEN
  CREATE POLICY request_scope ON ai_accounting_requests
  USING (tenant_id=current_setting('app.current_tenant_id',true)
    AND subject_id=current_setting('app.current_subject_id',true))
  WITH CHECK (tenant_id=current_setting('app.current_tenant_id',true)
    AND subject_id=current_setting('app.current_subject_id',true));
 END IF;
END $$;

CREATE TABLE plane_ai_usage (
    tenant_id uuid NOT NULL, id uuid NOT NULL, user_id uuid NOT NULL,
    model text NOT NULL, input_tokens bigint NOT NULL CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL CHECK (output_tokens >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    event_id uuid NOT NULL, envelope jsonb NOT NULL, delivered_at timestamptz,
    PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, event_id)
);
CREATE INDEX plane_ai_history ON plane_ai_usage (tenant_id, created_at DESC, id);
CREATE TABLE plane_ai_entitlements (
    tenant_id uuid NOT NULL, purchase_id uuid NOT NULL, buyer_id uuid NOT NULL,
    listing_id uuid NOT NULL, license_hash text NOT NULL,
    PRIMARY KEY (tenant_id, purchase_id)
);
CREATE TABLE plane_ai_budget_audit (
    tenant_id uuid NOT NULL, operation_id uuid NOT NULL, subject_id uuid NOT NULL,
    status text NOT NULL, unfunded_tokens bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id, operation_id)
);
ALTER TABLE plane_ai_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_usage FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_tenant ON plane_ai_usage
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_entitlements ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_entitlements FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_tenant ON plane_ai_entitlements
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_budget_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_budget_audit FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_tenant ON plane_ai_budget_audit
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
