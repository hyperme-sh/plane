-- AIuditor review session journal and per-attempt metering (hyperme-sh/plane#218).
CREATE TABLE ai_review_requests (
    tenant_id uuid NOT NULL,
    request_id uuid NOT NULL,
    state jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id)
);
CREATE TABLE plane_ai_review_attempts (
    tenant_id uuid NOT NULL,
    request_id uuid NOT NULL,
    attempt smallint NOT NULL CHECK (attempt IN (1, 2)),
    review_class text NOT NULL CHECK (review_class IN ('aiuditor.review', 'aiuditor.internal_evaluation')),
    outcome text NOT NULL,
    model text NOT NULL,
    provider text NOT NULL,
    input_tokens bigint NOT NULL CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL CHECK (output_tokens >= 0),
    cost_usd numeric(20, 10) NOT NULL CHECK (cost_usd >= 0),
    platform_only boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id, attempt)
);
CREATE INDEX plane_ai_review_attempts_class ON plane_ai_review_attempts (tenant_id, review_class, created_at DESC);
-- Per-request calibration for built-in review pricing; not a renter ledger charge.
CREATE TABLE plane_ai_review_usage (
    tenant_id uuid NOT NULL,
    request_id uuid NOT NULL,
    review_class text NOT NULL CHECK (review_class = 'aiuditor.review'),
    status text NOT NULL,
    organization_id uuid,
    user_id uuid,
    input_tokens bigint NOT NULL CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL CHECK (output_tokens >= 0),
    cost_usd numeric(20, 10) NOT NULL CHECK (cost_usd >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id)
);
ALTER TABLE ai_review_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_review_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_review_request_scope ON ai_review_requests
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_review_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_review_attempts FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_review_attempt_scope ON plane_ai_review_attempts
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE plane_ai_review_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_ai_review_usage FORCE ROW LEVEL SECURITY;
CREATE POLICY ai_review_usage_scope ON plane_ai_review_usage
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);