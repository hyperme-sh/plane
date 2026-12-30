-- Bind each attempt to its tenant as well as its billing record.
CREATE UNIQUE INDEX billing_records_tenant_id_pair ON billing_records (tenant_id, id);
CREATE TABLE payment_card_attempts (
    tenant_id uuid NOT NULL,
    billing_record_id uuid NOT NULL,
    context jsonb NOT NULL,
    address jsonb NOT NULL,
    tax jsonb,
    product_id text NOT NULL,
    livemode boolean NOT NULL,
    platform_id text,
    deadline bigint NOT NULL,
    intent_id text UNIQUE,
    fee_policy jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, billing_record_id),
    FOREIGN KEY (tenant_id, billing_record_id) REFERENCES billing_records(tenant_id, id) ON DELETE CASCADE
);
ALTER TABLE payment_card_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_card_attempts FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON payment_card_attempts
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
