-- Immutable issuer context. A task UUID cannot be reassigned after expiry.
CREATE TABLE ai_decision_tasks (
    tenant_id uuid NOT NULL,
    caller text NOT NULL,
    task_id uuid NOT NULL,
    billing text NOT NULL CHECK (billing IN ('platform', 'token', 'hourly', 'customer_key')),
    user_id uuid,
    organization_id uuid,
    allowed_models text[],
    capable_models text[],
    performance_pin text,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, caller, task_id),
    CHECK (billing = 'platform' OR user_id IS NOT NULL)
);
ALTER TABLE ai_decision_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_decision_tasks FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_decision_task_scope ON ai_decision_tasks
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
