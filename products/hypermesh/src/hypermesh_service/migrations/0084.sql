-- Decision class session journal and per-attempt metering (hyperme-sh/plane#237).
CREATE TABLE ai_decision_requests (
    tenant_id uuid NOT NULL,
    caller text NOT NULL,
    decision_class text NOT NULL CHECK (decision_class IN (
        'decision.model_review',
        'decision.model_selection',
        'decision.pricing_advice',
        'decision.placement_advice'
    )),
    request_id uuid NOT NULL,
    state jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, caller, decision_class, request_id)
);
CREATE TABLE plane_ai_decision_attempts (
    tenant_id uuid NOT NULL,
    caller text NOT NULL,
    decision_class text NOT NULL,
    request_id uuid NOT NULL,
    attempt smallint NOT NULL CHECK (attempt IN (1, 2)),
    task_id uuid,
    outcome text NOT NULL,
    model text NOT NULL,
    provider text NOT NULL,
    input_tokens bigint NOT NULL CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL CHECK (output_tokens >= 0),
    cost_usd numeric(20, 10) NOT NULL CHECK (cost_usd >= 0),
    platform_only boolean NOT NULL,
    hourly_internal boolean NOT NULL,
    customer_key boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, caller, decision_class, request_id, attempt)
);
CREATE INDEX plane_ai_decision_attempts_class
    ON plane_ai_decision_attempts (tenant_id, decision_class, created_at DESC);
-- Per-request decision metering; separate from AIuditor review calibration.
CREATE TABLE plane_ai_decision_usage (
    tenant_id uuid NOT NULL,
    caller text NOT NULL,
    decision_class text NOT NULL,
    request_id uuid NOT NULL,
    status text NOT NULL,
    task_id uuid,
    organization_id uuid,
    user_id uuid,
    input_tokens bigint NOT NULL CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL CHECK (output_tokens >= 0),
    cost_usd numeric(20, 10) NOT NULL CHECK (cost_usd >= 0),
    platform_only boolean NOT NULL,
    hourly_internal boolean NOT NULL,
    customer_key boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, caller, decision_class, request_id)
);
ALTER TABLE ai_decision_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_decision_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_decision_request_scope ON ai_decision_requests
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_decision_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_decision_attempts FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_decision_attempt_scope ON plane_ai_decision_attempts
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_decision_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_decision_usage FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_decision_usage_scope ON plane_ai_decision_usage
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);