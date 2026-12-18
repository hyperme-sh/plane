-- Billing, Connect and settlements in the Plane schema. Event tables are shared.
CREATE TABLE billing_records (
    id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    tenant_id UUID,
    scope VARCHAR(32) NOT NULL,
    actor VARCHAR(32) NOT NULL,
    user_id UUID,
    payment_type VARCHAR(64) NOT NULL,
    currency VARCHAR(8) NOT NULL,
    amount INTEGER,
    product_id VARCHAR(255),
    price_id VARCHAR(255),
    status VARCHAR(64) NOT NULL,
    current_period_end TIMESTAMP WITH TIME ZONE,
    canceled_at TIMESTAMP WITH TIME ZONE,
    cancellation_reason TEXT,
    metadata JSONB DEFAULT '{}'::jsonb NOT NULL,
    customer_reference VARCHAR(255),
    subscription_reference VARCHAR(255),
    checkout_reference VARCHAR(255),
    PRIMARY KEY (id)
)

;

CREATE INDEX ix_billing_session ON billing_records (checkout_reference);

CREATE INDEX ix_billing_tenant_sub ON billing_records (tenant_id, subscription_reference);

ALTER TABLE "billing_records" ENABLE ROW LEVEL SECURITY; ALTER TABLE "billing_records" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "billing_records" USING ((tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'') OR (tenant_id IS NULL AND nullif(current_setting('app.current_tenant_id',true),'') IS NULL))) WITH CHECK ((tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'') OR (tenant_id IS NULL AND nullif(current_setting('app.current_tenant_id',true),'') IS NULL)));


CREATE TABLE billing_tax_orders (
    revision_id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    billing_record_id UUID NOT NULL,
    seller_id UUID NOT NULL,
    livemode BOOLEAN DEFAULT false NOT NULL,
    supply VARCHAR(32) NOT NULL,
    fee_payer VARCHAR(32) NOT NULL,
    policy_version VARCHAR(72) NOT NULL,
    tax_code VARCHAR(13) NOT NULL,
    subtotal_cents INTEGER NOT NULL,
    country VARCHAR(2) NOT NULL,
    state VARCHAR(200) NOT NULL,
    postal_code VARCHAR(200) NOT NULL,
    city VARCHAR(200) NOT NULL,
    line1 VARCHAR(200) NOT NULL,
    line2 VARCHAR(200) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (revision_id),
    CONSTRAINT ck_tax_order_mode CHECK (NOT livemode),
    CONSTRAINT ck_tax_order_subtotal CHECK (subtotal_cents BETWEEN 1 AND 1000000),
    CONSTRAINT uq_tax_order_billing UNIQUE (billing_record_id),
    CONSTRAINT ck_tax_order_country CHECK (country ~ '^[A-Z]{2}$' AND (country <> 'US' OR state ~ '^[A-Z]{2}$')),
    CONSTRAINT uq_tax_order_scope UNIQUE (revision_id, tenant_id),
    CONSTRAINT ck_tax_order_commercial CHECK (supply IN ('owned', 'third_party') AND fee_payer IN ('host', 'renter')),
    CONSTRAINT ck_tax_order_address CHECK (length(trim(postal_code)) > 0 AND length(trim(city)) > 0 AND length(trim(line1)) > 0),
    CONSTRAINT ck_tax_order_policy CHECK (policy_version ~ '^EXAMPLE-[A-Za-z0-9_-]{1,64}$' AND tax_code ~ '^txcd_[0-9]{8}$')
)

;

ALTER TABLE "billing_tax_orders" ENABLE ROW LEVEL SECURITY; ALTER TABLE "billing_tax_orders" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "billing_tax_orders" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_control_proofs (
    id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    enrollment_attempt_id UUID NOT NULL,
    account_id VARCHAR(255) NOT NULL,
    bank_id VARCHAR(255) NOT NULL,
    owner_sub VARCHAR(512) NOT NULL,
    challenge_nonce VARCHAR(64) NOT NULL,
    ownership_snapshot JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    report JSONB,
    accepted_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    CONSTRAINT ck_control_bank CHECK (bank_id ~ '^ba_[A-Za-z0-9]+$'),
    CONSTRAINT ck_control_nonce CHECK (challenge_nonce ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_control_accepted CHECK ((report IS NULL AND accepted_at IS NULL) OR (report IS NOT NULL AND accepted_at IS NOT NULL AND accepted_at >= created_at AND accepted_at <= expires_at)),
    CONSTRAINT ck_control_lifetime CHECK (expires_at > created_at AND expires_at <= created_at + interval '5 minutes'),
    CONSTRAINT ck_control_account CHECK (account_id ~ '^acct_[A-Za-z0-9]+$'),
    CONSTRAINT uq_control_nonce UNIQUE (challenge_nonce),
    CONSTRAINT ck_control_owner CHECK (length(trim(owner_sub)) BETWEEN 1 AND 512)
)

;

CREATE INDEX ix_connect_control_proofs_tenant_id ON connect_control_proofs (tenant_id);

ALTER TABLE "connect_control_proofs" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_control_proofs" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_control_proofs" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_ended_sessions (
    session_key VARCHAR(64) NOT NULL,
    ended_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (session_key),
    CONSTRAINT ck_ended_session_key CHECK (session_key ~ '^[0-9a-f]{64}$')
)

;

CREATE INDEX ix_connect_ended_sessions_expiry ON connect_ended_sessions (ended_at);


CREATE TABLE connect_payout_locations (
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    revision UUID NOT NULL,
    status VARCHAR(16) NOT NULL,
    address_digest VARCHAR(64),
    state VARCHAR(2),
    county_fips VARCHAR(5),
    expires_at TIMESTAMP WITH TIME ZONE,
    account_id VARCHAR(255),
    enrollment_attempt_id UUID,
    PRIMARY KEY (tenant_id, host_org_id),
    CONSTRAINT ck_payout_location_status CHECK (status IN ('pending', 'verified')),
    CONSTRAINT ck_payout_location_evidence CHECK (status <> 'verified' OR (address_digest IS NOT NULL AND expires_at IS NOT NULL AND county_fips IS NOT NULL))
)

;

ALTER TABLE "connect_payout_locations" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_payout_locations" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_payout_locations" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_recipient_accounts (
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    livemode BOOLEAN DEFAULT false NOT NULL,
    attempt_id UUID NOT NULL,
    attempted_at TIMESTAMP WITH TIME ZONE NOT NULL,
    payout_method VARCHAR(16) DEFAULT 'fiat_bank' NOT NULL,
    eligibility_rule_version VARCHAR(64) DEFAULT 'fiat-us/v1' NOT NULL,
    legal_type VARCHAR(32) NOT NULL,
    initiated_by_sub VARCHAR(512),
    country VARCHAR(2) NOT NULL,
    state VARCHAR(2),
    adoption JSONB,
    adoption_result JSONB,
    provider_account_reference VARCHAR(255),
    creation_status VARCHAR(32) DEFAULT 'pending_creation' NOT NULL,
    capability_status VARCHAR(64),
    capability_observed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (tenant_id, host_org_id),
    CONSTRAINT ck_recipient_adoption_binding CHECK (adoption IS NULL OR provider_account_reference IS NULL OR provider_account_reference = adoption->>'account_id'),
    CONSTRAINT ck_connect_recipient_mode CHECK (NOT livemode),
    CONSTRAINT ck_connect_recipient_state CHECK ((country = 'US' AND state IS NOT NULL AND state IN ('AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'DC', 'FL', 'GA', 'HI', 'ID', 'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM', 'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA', 'WV', 'WI', 'WY') AND (payout_method = 'fiat_bank' OR state NOT IN ('NY', 'HI'))) OR (country <> 'US' AND state IS NULL)),
    CONSTRAINT ck_connect_recipient_legal_type CHECK (legal_type IN ('individual', 'sole_proprietor') OR (payout_method = 'fiat_bank' AND legal_type = 'company')),
    CONSTRAINT ck_connect_recipient_observation CHECK ((capability_status IS NULL AND capability_observed_at IS NULL) OR (provider_account_reference IS NOT NULL AND capability_status IS NOT NULL AND length(trim(capability_status)) > 0 AND capability_observed_at IS NOT NULL)),
    CONSTRAINT ck_recipient_adoption_result CHECK (adoption_result IS NULL OR (adoption IS NOT NULL AND provider_account_reference IS NOT NULL AND creation_status = 'bound' AND jsonb_typeof(adoption_result) = 'object')),
    CONSTRAINT uq_connect_recipient_account UNIQUE (provider_account_reference),
    CONSTRAINT ck_connect_recipient_account CHECK (provider_account_reference IS NULL OR provider_account_reference ~ '^acct_[A-Za-z0-9]+$'),
    CONSTRAINT ck_connect_recipient_binding CHECK ((creation_status = 'bound' AND provider_account_reference IS NOT NULL) OR (creation_status IN ('pending_creation', 'reconciliation_required') AND provider_account_reference IS NULL)),
    CONSTRAINT ck_connect_recipient_country CHECK (country ~ '^[A-Z]{2}$'),
    CONSTRAINT ck_recipient_adoption_plan CHECK (adoption IS NULL OR (jsonb_typeof(adoption) = 'object' AND adoption ?& ARRAY['account_id','owner_sub','mapping','ownership','original'] AND jsonb_typeof(adoption->'account_id') = 'string' AND jsonb_typeof(adoption->'owner_sub') = 'string' AND jsonb_typeof(adoption->'mapping') = 'object' AND jsonb_typeof(adoption->'ownership') = 'object' AND jsonb_typeof(adoption->'original') = 'object' AND adoption->>'account_id' ~ '^acct_[A-Za-z0-9]+$' AND length(adoption->>'owner_sub') BETWEEN 1 AND 512)),
    CONSTRAINT uq_connect_recipient_attempt UNIQUE (attempt_id),
    CONSTRAINT ck_connect_recipient_payout_policy CHECK ((payout_method = 'fiat_bank' AND eligibility_rule_version = 'fiat-us/v1') OR (payout_method = 'usdc' AND eligibility_rule_version = 'usdc-stablecoin/v1'))
)

;

CREATE UNIQUE INDEX uq_recipient_reserved_account ON connect_recipient_accounts (COALESCE(provider_account_reference, adoption->>'account_id'));

ALTER TABLE "connect_recipient_accounts" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_recipient_accounts" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_recipient_accounts" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE crypto_agent_budgets (
    id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    user_id UUID,
    label VARCHAR(255),
    owner_pubkey TEXT NOT NULL,
    mint_pubkey TEXT NOT NULL,
    ceiling_lamports BIGINT NOT NULL,
    allocated_lamports BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id)
)

;

CREATE INDEX ix_crypto_agent_budgets_tenant ON crypto_agent_budgets (tenant_id);

ALTER TABLE "crypto_agent_budgets" ENABLE ROW LEVEL SECURITY; ALTER TABLE "crypto_agent_budgets" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "crypto_agent_budgets" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE host_payout_addresses (
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    chain_id INTEGER NOT NULL,
    address VARCHAR(42) NOT NULL,
    verified_by_sub VARCHAR(512) NOT NULL,
    proof_audience VARCHAR(256) NOT NULL,
    proof_message_hash VARCHAR(64) NOT NULL,
    proof_signature_hash VARCHAR(64) NOT NULL,
    verified_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (tenant_id, host_org_id, chain_id),
    CONSTRAINT ck_payout_address_audience CHECK (length(proof_audience) BETWEEN 1 AND 256),
    CONSTRAINT ck_payout_signature_hash CHECK (proof_signature_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_payout_address_base_chain CHECK (chain_id IN (8453, 84532)),
    CONSTRAINT ck_payout_address_hex CHECK (address ~ '^0x[0-9a-fA-F]{40}$'),
    CONSTRAINT ck_payout_address_subject CHECK (length(verified_by_sub) BETWEEN 1 AND 512),
    CONSTRAINT ck_payout_message_hash CHECK (proof_message_hash ~ '^[0-9a-f]{64}$')
)

;

ALTER TABLE "host_payout_addresses" ENABLE ROW LEVEL SECURITY; ALTER TABLE "host_payout_addresses" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "host_payout_addresses" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE payer_mismatch_accounts (
    account_key VARCHAR(64) NOT NULL,
    day DATE NOT NULL,
    mismatches INTEGER DEFAULT '0' NOT NULL,
    reserved_count INTEGER DEFAULT '0' NOT NULL,
    reserved_cents BIGINT DEFAULT '0' NOT NULL,
    last_mismatch_at TIMESTAMP WITH TIME ZONE,
    last_checkout_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (account_key),
    CONSTRAINT ck_mismatch_account_key CHECK (account_key ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_mismatch_counters CHECK (mismatches >= 0 AND reserved_count >= 0 AND reserved_cents >= 0),
    CONSTRAINT ck_mismatch_budget CHECK (reserved_count <= 2 AND reserved_cents <= 5000),
    CONSTRAINT ck_mismatch_reservations CHECK (reserved_count <= mismatches)
)

;


CREATE TABLE payment_provider_settings (
    id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    tenant_id UUID,
    default_currency VARCHAR(8) NOT NULL,
    webhook_secret TEXT NOT NULL,
    mode VARCHAR(32) NOT NULL,
    trial_period_days INTEGER NOT NULL,
    provider_secret_key TEXT,
    PRIMARY KEY (id)
)

;

ALTER TABLE "payment_provider_settings" ENABLE ROW LEVEL SECURITY; ALTER TABLE "payment_provider_settings" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "payment_provider_settings" USING ((tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'') OR (tenant_id IS NULL AND nullif(current_setting('app.current_tenant_id',true),'') IS NULL))) WITH CHECK ((tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'') OR (tenant_id IS NULL AND nullif(current_setting('app.current_tenant_id',true),'') IS NULL)));


CREATE TABLE billing_tax_calculations (
    revision_id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    attempted_at TIMESTAMP WITH TIME ZONE NOT NULL,
    status VARCHAR(32) DEFAULT 'attempted' NOT NULL,
    provider_id VARCHAR(208),
    tax_cents INTEGER,
    total_cents INTEGER,
    expires_at TIMESTAMP WITH TIME ZONE,
    breakdown JSONB,
    PRIMARY KEY (revision_id),
    CONSTRAINT uq_tax_calculation_provider UNIQUE (provider_id),
    CONSTRAINT ck_tax_calculation_quote CHECK (tax_cents BETWEEN 0 AND 1000000 AND total_cents BETWEEN 50 AND 1000000 AND expires_at > attempted_at AND jsonb_typeof(breakdown) = 'array' AND jsonb_array_length(breakdown) > 0),
    CONSTRAINT ck_tax_calculation_id CHECK (provider_id IS NULL OR provider_id ~ '^taxcalc_[A-Za-z0-9_]{1,200}$'),
    CONSTRAINT fk_tax_calculation_scope FOREIGN KEY(revision_id, tenant_id) REFERENCES billing_tax_orders (revision_id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT ck_tax_calculation_evidence CHECK ((status <> 'bound' AND provider_id IS NULL AND tax_cents IS NULL AND total_cents IS NULL AND expires_at IS NULL AND breakdown IS NULL) OR (status = 'bound' AND provider_id IS NOT NULL AND tax_cents IS NOT NULL AND total_cents IS NOT NULL AND expires_at IS NOT NULL AND breakdown IS NOT NULL)),
    CONSTRAINT ck_tax_calculation_status CHECK (status IN ('attempted', 'reconciliation_required', 'bound'))
)

;

ALTER TABLE "billing_tax_calculations" ENABLE ROW LEVEL SECURITY; ALTER TABLE "billing_tax_calculations" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "billing_tax_calculations" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_access_states (
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    policy VARCHAR(32) NOT NULL,
    epoch BIGINT DEFAULT '1' NOT NULL,
    enabled BOOLEAN DEFAULT false NOT NULL,
    money_operations JSONB DEFAULT '{}'::jsonb NOT NULL,
    lifecycle JSONB DEFAULT '{}'::jsonb NOT NULL,
    PRIMARY KEY (tenant_id, host_org_id),
    CONSTRAINT ck_access_money CHECK (jsonb_typeof(money_operations) = 'object'),
    CONSTRAINT ck_access_lifecycle CHECK (jsonb_typeof(lifecycle) = 'object'),
    FOREIGN KEY(tenant_id, host_org_id) REFERENCES connect_recipient_accounts (tenant_id, host_org_id) ON DELETE RESTRICT,
    CONSTRAINT ck_access_epoch CHECK (epoch >= 1),
    CONSTRAINT ck_access_policy CHECK (policy IN ('express-probe/v1', 'embedded-api/v1'))
)

;

CREATE INDEX ix_connect_access_enabled_lifecycle ON connect_access_states (tenant_id, host_org_id) WHERE policy = 'embedded-api/v1' AND enabled IS TRUE;

ALTER TABLE "connect_access_states" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_access_states" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_access_states" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_access_grants (
    id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    enrollment_attempt_id UUID NOT NULL,
    platform_id VARCHAR(255) NOT NULL,
    account_id VARCHAR(255) NOT NULL,
    owner_sub VARCHAR(512) NOT NULL,
    member_id VARCHAR(512) NOT NULL,
    issuer_session VARCHAR(512) NOT NULL,
    purpose VARCHAR(16) NOT NULL,
    policy VARCHAR(32) NOT NULL,
    policy_hash VARCHAR(64) NOT NULL,
    epoch BIGINT NOT NULL,
    parameters JSONB NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (idempotency_key),
    CONSTRAINT ck_grant_parameters CHECK (jsonb_typeof(parameters) = 'object'),
    FOREIGN KEY(tenant_id, host_org_id) REFERENCES connect_access_states (tenant_id, host_org_id) ON DELETE RESTRICT,
    CONSTRAINT ck_access_purpose CHECK (purpose IN ('view', 'onboarding', 'maintenance')),
    CONSTRAINT ck_grant_actor CHECK (length(owner_sub) BETWEEN 1 AND 512 AND length(issuer_session) BETWEEN 1 AND 512 AND length(member_id) BETWEEN 1 AND 512),
    CONSTRAINT ck_grant_hash CHECK (policy_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_grant_policy CHECK (epoch >= 1 AND policy = 'embedded-api/v1'),
    CONSTRAINT uq_access_grant_tenant UNIQUE (id, tenant_id)
)

;

CREATE INDEX ix_connect_access_grants_tenant_id ON connect_access_grants (tenant_id);

ALTER TABLE "connect_access_grants" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_access_grants" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_access_grants" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_bank_approvals (
    id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    host_org_id UUID NOT NULL,
    enrollment_attempt_id UUID NOT NULL,
    account_id VARCHAR(255) NOT NULL,
    platform_id VARCHAR(255) NOT NULL,
    bank_id VARCHAR(255) NOT NULL,
    owner_sub VARCHAR(512) NOT NULL,
    member_id VARCHAR(512) NOT NULL,
    epoch BIGINT NOT NULL,
    policy_hashes JSONB NOT NULL,
    bank_observation JSONB NOT NULL,
    second_factor_at TIMESTAMP WITH TIME ZONE NOT NULL,
    approved_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_bank_approval_epoch CHECK (epoch >= 1),
    FOREIGN KEY(tenant_id, host_org_id) REFERENCES connect_access_states (tenant_id, host_org_id) ON DELETE RESTRICT,
    CONSTRAINT ck_bank_approval_native_ids CHECK (account_id ~ '^acct_[A-Za-z0-9]+$' AND platform_id ~ '^acct_[A-Za-z0-9]+$' AND bank_id ~ '^ba_[A-Za-z0-9]+$' AND account_id <> platform_id),
    CONSTRAINT ck_bank_approval_actor CHECK (length(owner_sub) BETWEEN 1 AND 512 AND length(member_id) BETWEEN 1 AND 512),
    CONSTRAINT ck_bank_approval_observations CHECK (jsonb_typeof(policy_hashes) = 'object' AND jsonb_typeof(bank_observation) = 'object')
)

;

CREATE INDEX ix_connect_bank_approvals_tenant_id ON connect_bank_approvals (tenant_id);

ALTER TABLE "connect_bank_approvals" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_bank_approvals" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_bank_approvals" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE connect_access_results (
    grant_id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    request_id VARCHAR(255) NOT NULL,
    permissions JSONB NOT NULL,
    PRIMARY KEY (grant_id),
    CONSTRAINT ck_access_result_provenance CHECK (request_id ~ '^req_[A-Za-z0-9_]{1,200}$' AND jsonb_typeof(permissions) = 'object'),
    FOREIGN KEY(grant_id, tenant_id) REFERENCES connect_access_grants (id, tenant_id) ON DELETE RESTRICT
)

;

CREATE INDEX ix_connect_access_results_tenant_id ON connect_access_results (tenant_id);

ALTER TABLE "connect_access_results" ENABLE ROW LEVEL SECURITY; ALTER TABLE "connect_access_results" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "connect_access_results" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE payment_obligation_handoffs (
    tenant_id uuid PRIMARY KEY,
    export_sha256 text NOT NULL,
    source_revision text NOT NULL,
    row_count integer NOT NULL CHECK (row_count >= 0),
    export_payload jsonb NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE payment_outcome_inbox (
    event_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    payload_sha256 text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE payment_obligations (
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    billing_record_id uuid NOT NULL,
    host_org_id uuid NOT NULL,
    host_wallet text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('p1_hardware','p2_loaded_model')),
    gross_cents bigint NOT NULL CHECK (gross_cents >= 0),
    take_bps integer NOT NULL CHECK (take_bps BETWEEN 0 AND 10000),
    net_cents bigint NOT NULL CHECK (net_cents >= 0),
    net_usdc_atoms bigint NOT NULL CHECK (net_usdc_atoms >= 0),
    source_event_id uuid NOT NULL,
    observed_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, lease_id),
    UNIQUE (tenant_id, billing_record_id)
);

ALTER TABLE payment_outcome_inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_outcome_inbox FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_outcome_inbox_tenant ON payment_outcome_inbox
 USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

ALTER TABLE payment_obligations ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_obligations FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_obligations_tenant ON payment_obligations
 USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

ALTER TABLE payment_obligation_handoffs ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_obligation_handoffs FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_obligation_handoffs_tenant ON payment_obligation_handoffs
 USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);



CREATE TABLE payment_allocation_refunds (
 tenant_id uuid NOT NULL, lease_id uuid NOT NULL, billing_record_id uuid NOT NULL,
 operation_id uuid NOT NULL, original_net_usdc_atoms bigint NOT NULL,
 decided_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (tenant_id,lease_id), UNIQUE (tenant_id,operation_id)
);
ALTER TABLE payment_allocation_refunds ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_allocation_refunds FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_allocation_refunds_tenant ON payment_allocation_refunds
 USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
CREATE TABLE payment_allocations (
 tenant_id uuid NOT NULL, lease_id uuid NOT NULL, billing_record_id uuid NOT NULL,
 host_org_id uuid NOT NULL, host_wallet text NOT NULL, kind text NOT NULL,
 gross_cents bigint NOT NULL CHECK (gross_cents >= 0),
 processing_fee_cents bigint NOT NULL CHECK (processing_fee_cents >= 0),
 platform_take_cents bigint NOT NULL CHECK (platform_take_cents >= 0),
 take_bps integer NOT NULL CHECK (take_bps BETWEEN 0 AND 10000),
 net_cents bigint NOT NULL CHECK (net_cents >= 0),
 net_usdc_atoms bigint NOT NULL CHECK (net_usdc_atoms >= 0),
 refunded boolean NOT NULL DEFAULT false,
 PRIMARY KEY (tenant_id, lease_id), UNIQUE (tenant_id, billing_record_id),
 CHECK (gross_cents = processing_fee_cents + platform_take_cents + net_cents),
 CHECK (net_usdc_atoms = net_cents * 10000)
);
ALTER TABLE payment_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_allocations FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_allocations_tenant ON payment_allocations
 USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);



CREATE TABLE payment_settlement_intents (
    tenant_id uuid NOT NULL,
    signer text NOT NULL,
    idempotency_key text NOT NULL,
    payload_sha256 text NOT NULL,
    lease_id uuid NOT NULL,
    processor_reference uuid NOT NULL,
    status text NOT NULL CHECK(status IN ('accepted','refused','pending')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(tenant_id,signer,idempotency_key)
);
ALTER TABLE payment_settlement_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_settlement_intents FORCE ROW LEVEL SECURITY;
CREATE POLICY payment_settlement_tenant ON payment_settlement_intents
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);


CREATE FUNCTION payment_require_private_test_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM test_authority.require_test_database();
    RETURN OLD;
END;
$$;

CREATE TRIGGER private_test_delete BEFORE DELETE ON billing_records FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();

CREATE TRIGGER private_test_delete BEFORE DELETE ON payment_allocations FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();

CREATE TRIGGER private_test_delete BEFORE DELETE ON payment_obligations FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();

CREATE TRIGGER private_test_delete BEFORE DELETE ON payment_allocation_refunds FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();

CREATE TRIGGER private_test_delete BEFORE DELETE ON payment_obligation_handoffs FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();

CREATE TRIGGER private_test_delete BEFORE DELETE ON payment_settlement_intents FOR EACH ROW EXECUTE FUNCTION payment_require_private_test_delete();
