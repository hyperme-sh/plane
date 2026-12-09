-- Fresh owner baseline. Foreign identity references are validated over HTTP.


CREATE TABLE host_organization_bindings (
	tenant_id UUID NOT NULL,
	keycloak_sub VARCHAR(512) NOT NULL,
	organization_id UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (tenant_id, keycloak_sub),
	CONSTRAINT uq_host_org_binding_organization UNIQUE (organization_id)
)

;

ALTER TABLE "host_organization_bindings" ENABLE ROW LEVEL SECURITY; ALTER TABLE "host_organization_bindings" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "host_organization_bindings" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_auditor_tickets (
	ticket_id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	site_id VARCHAR(128) NOT NULL,
	ticket_schema VARCHAR(64) NOT NULL,
	trace_id UUID NOT NULL,
	receipt_id UUID,
	held_call_id UUID NOT NULL,
	reason_code VARCHAR(64) NOT NULL,
	severity VARCHAR(16) NOT NULL,
	text_redacted VARCHAR(1000) NOT NULL,
	display JSONB NOT NULL,
	status VARCHAR(16) NOT NULL,
	resolution VARCHAR(16),
	resolved_by VARCHAR(256),
	resolved_at TIMESTAMP WITH TIME ZONE,
	patch JSONB,
	notes_redacted VARCHAR(1000),
	site_acked_receipt_id UUID,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (ticket_id)
)

;

CREATE INDEX ix_hm_auditor_tickets_tenant ON hypermesh_auditor_tickets (tenant_id);

CREATE INDEX ix_hm_auditor_tickets_tenant_site ON hypermesh_auditor_tickets (tenant_id, site_id);

ALTER TABLE "hypermesh_auditor_tickets" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_auditor_tickets" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_auditor_tickets" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_catalog (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	catalog_id VARCHAR(64) NOT NULL,
	artifact_name VARCHAR(256) NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	file_hash VARCHAR(256),
	image_digest VARCHAR(256),
	quant VARCHAR(32),
	format VARCHAR(32),
	runtime VARCHAR(64),
	advertised_context INTEGER,
	certified BOOLEAN NOT NULL,
	tokens_per_sec FLOAT,
	per_1k_token_cents INTEGER NOT NULL,
	loaded_hour_min_cents INTEGER NOT NULL,
	origin VARCHAR(16) DEFAULT 'seed' NOT NULL,
	admission_id UUID,
	size_bytes BIGINT,
	onboarding_source_ref VARCHAR(1024),
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_catalog_tenant_id UNIQUE (tenant_id, catalog_id)
)

;

CREATE INDEX ix_hm_catalog_tenant ON hypermesh_catalog (tenant_id);

ALTER TABLE "hypermesh_catalog" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_catalog" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_catalog" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_devices (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	host_org_id UUID NOT NULL,
	host_name VARCHAR(128),
	archived_at TIMESTAMP WITH TIME ZONE,
	serial VARCHAR(128) NOT NULL,
	path_a JSONB NOT NULL,
	path_b_state VARCHAR(32) NOT NULL,
	loaded_instance_state VARCHAR(32) NOT NULL,
	loaded_catalog_id VARCHAR(64),
	enroll_token_hash VARCHAR(64),
	enroll_token_used_hash VARCHAR(64),
	enroll_token_prefix VARCHAR(16),
	device_secret_hash VARCHAR(64),
	credential_prefix VARCHAR(16),
	enrolled BOOLEAN NOT NULL,
	last_heartbeat_at TIMESTAMP WITH TIME ZONE,
	last_path_b_at TIMESTAMP WITH TIME ZONE,
	environment_changed_at TIMESTAMP WITH TIME ZONE,
	observed_environment_hash VARCHAR(71),
	certified_environment_hash VARCHAR(71),
	last_image_hash VARCHAR(128),
	last_loaded_model_hash VARCHAR(128),
	last_uptime_s INTEGER,
	last_thermal_c NUMERIC,
	usdc_pubkey VARCHAR(64),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	sell_state VARCHAR(16) NOT NULL,
	site_id VARCHAR(128),
	role VARCHAR(16) NOT NULL,
	host_type VARCHAR(16) DEFAULT 'model' NOT NULL,
	schedule_hold BOOLEAN DEFAULT false NOT NULL,
	lab BOOLEAN DEFAULT false NOT NULL,
	wg_public_key VARCHAR(128),
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_devices_tenant ON hypermesh_devices (tenant_id);

CREATE INDEX ix_hm_devices_tenant_site ON hypermesh_devices (tenant_id, site_id);

CREATE UNIQUE INDEX uq_hm_devices_tenant_host_name ON hypermesh_devices (tenant_id, host_name) WHERE archived_at IS NULL AND enrolled AND host_name IS NOT NULL;

CREATE UNIQUE INDEX uq_hm_devices_tenant_serial ON hypermesh_devices (tenant_id, serial) WHERE archived_at IS NULL;

CREATE UNIQUE INDEX uq_hm_devices_wg_key ON hypermesh_devices (wg_public_key) WHERE wg_public_key IS NOT NULL;

ALTER TABLE "hypermesh_devices" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_devices" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_devices" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_fleet_health_config (
	tenant_id UUID NOT NULL,
	heartbeat_stale_s INTEGER NOT NULL,
	handshake_stale_s INTEGER NOT NULL,
	sync_fail_s INTEGER NOT NULL,
	expected_build_commit VARCHAR(64),
	PRIMARY KEY (tenant_id),
	CONSTRAINT ck_hm_fleet_cfg_handshake CHECK (handshake_stale_s >= 1),
	CONSTRAINT ck_hm_fleet_cfg_sync CHECK (sync_fail_s >= 1),
	CONSTRAINT ck_hm_fleet_cfg_commit CHECK (expected_build_commit IS NULL OR expected_build_commit ~ '^[0-9a-f]{1,64}$'),
	CONSTRAINT ck_hm_fleet_cfg_heartbeat CHECK (heartbeat_stale_s >= 1)
)

;

ALTER TABLE "hypermesh_fleet_health_config" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_fleet_health_config" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_fleet_health_config" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_gateway_metrics (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	gateway_id UUID NOT NULL,
	tunnel_id UUID,
	lease_id UUID,
	bytes_in BIGINT NOT NULL,
	bytes_out BIGINT NOT NULL,
	handshake_count INTEGER NOT NULL,
	recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_gateway_metrics_tenant ON hypermesh_gateway_metrics (tenant_id);

ALTER TABLE "hypermesh_gateway_metrics" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_gateway_metrics" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_gateway_metrics" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_gateways (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	name VARCHAR(128) NOT NULL,
	secret_hash VARCHAR(64),
	credential_prefix VARCHAR(16),
	role VARCHAR(16) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_gateways_tenant_name UNIQUE (tenant_id, name)
)

;

CREATE INDEX ix_hm_gateways_tenant ON hypermesh_gateways (tenant_id);

ALTER TABLE "hypermesh_gateways" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_gateways" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_gateways" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_hardware_classes (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	vendor VARCHAR(64) NOT NULL,
	sku VARCHAR(128) NOT NULL,
	module VARCHAR(64) NOT NULL,
	memory_gb INTEGER NOT NULL,
	public_sku BOOLEAN NOT NULL,
	path_b_suite_id VARCHAR(64) NOT NULL,
	hourly_rate_cents INTEGER NOT NULL,
	advertised_envelope TEXT,
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_hw_class_tenant_id UNIQUE (tenant_id, class_id)
)

;

CREATE INDEX ix_hm_hw_classes_tenant ON hypermesh_hardware_classes (tenant_id);

ALTER TABLE "hypermesh_hardware_classes" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_hardware_classes" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_hardware_classes" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_host_cert_overrides (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	status VARCHAR(16) NOT NULL,
	preempt BOOLEAN NOT NULL,
	preempted_lease_id UUID,
	lease_stop_job_id UUID,
	cert_job_id UUID,
	held_at TIMESTAMP WITH TIME ZONE NOT NULL,
	restored_at TIMESTAMP WITH TIME ZONE,
	completed_at TIMESTAMP WITH TIME ZONE,
	fail_closed BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_host_cert_overrides_tenant ON hypermesh_host_cert_overrides (tenant_id);

CREATE INDEX ix_hm_host_cert_overrides_tenant_device ON hypermesh_host_cert_overrides (tenant_id, device_id);

ALTER TABLE "hypermesh_host_cert_overrides" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_host_cert_overrides" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_host_cert_overrides" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_jobs (
	lab_binding JSONB,
	result_effects_completed_at TIMESTAMP WITH TIME ZONE,
	environment_hash VARCHAR(71),
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	suite_id VARCHAR(64),
	kind VARCHAR(32) NOT NULL,
	status VARCHAR(32) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	completed_at TIMESTAMP WITH TIME ZONE,
	image_hash VARCHAR(256),
	lease_id UUID,
	catalog_id VARCHAR(64),
	image_digest VARCHAR(256),
	source_ref VARCHAR(1024),
	file_hash VARCHAR(256),
	size_bytes BIGINT,
	runtime VARCHAR(64),
	ticket TEXT,
	until TIMESTAMP WITH TIME ZONE,
	sell_state VARCHAR(16),
	dispatch_skip_reason VARCHAR(256),
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_jobs_pending_device ON hypermesh_jobs (tenant_id, device_id, created_at, id) WHERE status = 'pending';

CREATE INDEX ix_hm_jobs_tenant ON hypermesh_jobs (tenant_id);

ALTER TABLE "hypermesh_jobs" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_jobs" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_jobs" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_lease_audit (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	lease_id UUID NOT NULL,
	status VARCHAR(32) NOT NULL,
	kind VARCHAR(32) NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	catalog_id VARCHAR(64),
	recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
	reason VARCHAR(128),
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_lease_audit_tenant ON hypermesh_lease_audit (tenant_id);

CREATE INDEX ix_hm_lease_audit_tenant_lease ON hypermesh_lease_audit (tenant_id, lease_id);

ALTER TABLE "hypermesh_lease_audit" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_lease_audit" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_lease_audit" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_leases (
	offer_request_sha256 VARCHAR(64),
	protection_policy_version INTEGER DEFAULT '1' NOT NULL,
	protection_requirements JSONB DEFAULT '[]'::jsonb NOT NULL,
	private_model JSONB,
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	kind VARCHAR(32) NOT NULL,
	status VARCHAR(32) NOT NULL,
	renter_user_id UUID NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	catalog_id VARCHAR(64),
	device_id UUID,
	host_org_id UUID,
	reserved_hours INTEGER NOT NULL,
	billing_record_id UUID,
	checkout_url TEXT,
	processing_fee_policy JSONB,
	gross_cents INTEGER,
	payment_amount_atoms BIGINT,
	payment_test_credit_available BOOLEAN DEFAULT 'false' NOT NULL,
	token_count INTEGER NOT NULL,
	loaded_hours INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	self_use BOOLEAN DEFAULT 'false' NOT NULL,
	activated_at TIMESTAMP WITH TIME ZONE,
	ended_at TIMESTAMP WITH TIME ZONE,
	failed_at TIMESTAMP WITH TIME ZONE,
	close_requested_at TIMESTAMP WITH TIME ZONE,
	purpose VARCHAR(32) NOT NULL,
	contract_id UUID,
	contract_until TIMESTAMP WITH TIME ZONE,
	ruleset_version VARCHAR(64),
	throughput_map_version VARCHAR(96),
	PRIMARY KEY (id),
	CONSTRAINT ck_hm_lease_protection CHECK (protection_policy_version = 1 AND protection_requirements IN ('[]'::jsonb, '["physical_memory"]'::jsonb, '["confidential_execution"]'::jsonb, '["physical_memory","confidential_execution"]'::jsonb, '["confidential_execution","physical_memory"]'::jsonb))
)

;

CREATE INDEX ix_hm_leases_tenant ON hypermesh_leases (tenant_id);

CREATE INDEX ix_hm_leases_tenant_live ON hypermesh_leases (tenant_id, status) WHERE status IN ('starting', 'active');

ALTER TABLE "hypermesh_leases" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_leases" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_leases" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_account_budgets (
	account VARCHAR(24) NOT NULL,
	reserved_entries BIGINT NOT NULL,
	PRIMARY KEY (account),
	CONSTRAINT ck_hm_account_entries CHECK (reserved_entries >= 0)
)

;


CREATE TABLE hypermesh_model_owner_closures (
	tenant_id UUID NOT NULL,
	owner_sub VARCHAR(512) NOT NULL,
	closed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
	reason VARCHAR(256) NOT NULL,
	PRIMARY KEY (tenant_id, owner_sub),
	CONSTRAINT ck_hm_model_closure_time CHECK (closed_at <= recorded_at)
)

;

ALTER TABLE "hypermesh_model_owner_closures" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_owner_closures" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_owner_closures" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_owner_erasures (
	tenant_id UUID NOT NULL,
	owner_sub VARCHAR(512) NOT NULL,
	closed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	completed_at TIMESTAMP WITH TIME ZONE,
	revisions BIGINT DEFAULT '0' NOT NULL,
	validations BIGINT DEFAULT '0' NOT NULL,
	lease_targets BIGINT DEFAULT '0' NOT NULL,
	PRIMARY KEY (tenant_id, owner_sub),
	CONSTRAINT ck_hm_owner_erasure_counts CHECK (revisions >= 0 AND validations >= 0 AND lease_targets >= 0)
)

;

ALTER TABLE "hypermesh_model_owner_erasures" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_owner_erasures" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_owner_erasures" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_revisions (
	cleanup_claim_until TIMESTAMP WITH TIME ZONE,
	revoked_at TIMESTAMP WITH TIME ZONE,
	delete_requested_at TIMESTAMP WITH TIME ZONE,
	retain_until TIMESTAMP WITH TIME ZONE,
	retention_hold BOOLEAN DEFAULT 'false' NOT NULL,
	lifecycle_audit JSONB,
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	owner_sub VARCHAR(512) NOT NULL,
	request_id UUID NOT NULL,
	name VARCHAR(128) NOT NULL,
	license VARCHAR(64) NOT NULL,
	size_bytes BIGINT NOT NULL,
	state VARCHAR(16) NOT NULL,
	manifest JSONB NOT NULL,
	storage_account VARCHAR(24) NOT NULL,
	storage_container VARCHAR(63) NOT NULL,
	sealed_files JSONB,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	sealed_at TIMESTAMP WITH TIME ZONE,
	scan_evidence JSONB,
	inspection JSONB,
	inspection_failures JSONB,
	inspection_claim_id UUID,
	inspection_claim_until TIMESTAMP WITH TIME ZONE,
	scan_state VARCHAR(16) DEFAULT 'pending' NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_revision_request UNIQUE (tenant_id, owner_sub, request_id),
	CONSTRAINT ck_hm_revision_size CHECK (size_bytes > 0 AND size_bytes <= 50000000000),
	CONSTRAINT ck_hm_revision_state CHECK (state IN ('uploading', 'sealed', 'aborted', 'revoked', 'deleting', 'deleted'))
)

;

CREATE INDEX ix_hm_revision_owner ON hypermesh_model_revisions (tenant_id, owner_sub, created_at);

ALTER TABLE "hypermesh_model_revisions" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_revisions" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_revisions" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_storage_health (
	tenant_id UUID NOT NULL,
	account VARCHAR(24) NOT NULL,
	observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	physical_bytes BIGINT NOT NULL,
	version_count BIGINT NOT NULL,
	queue_age_seconds BIGINT NOT NULL,
	janitor_at TIMESTAMP WITH TIME ZONE NOT NULL,
	healthy BOOLEAN NOT NULL,
	PRIMARY KEY (tenant_id, account)
)

;

ALTER TABLE "hypermesh_model_storage_health" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_storage_health" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_storage_health" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_payment_callback_claims (
	tenant_id UUID NOT NULL,
	billing_record_id UUID NOT NULL,
	token UUID NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (tenant_id, billing_record_id)
)

;

ALTER TABLE "hypermesh_payment_callback_claims" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_payment_callback_claims" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_payment_callback_claims" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_pricing_pools (
	pool_id VARCHAR(129) NOT NULL,
	tenant_id UUID NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	region VARCHAR(64) DEFAULT 'default' NOT NULL,
	kind VARCHAR(2) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (pool_id),
	CONSTRAINT ck_hm_pricing_pool_id_shape CHECK (pool_id = class_id || '@' || region),
	CONSTRAINT ck_hm_pricing_pool_kind CHECK (kind IN ('P1', 'P2'))
)

;

CREATE INDEX ix_hm_pricing_pools_tenant ON hypermesh_pricing_pools (tenant_id);

ALTER TABLE "hypermesh_pricing_pools" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_pricing_pools" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_pricing_pools" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_pricing_rounds (
	round_id VARCHAR(128) NOT NULL,
	tenant_id UUID NOT NULL,
	round_start TIMESTAMP WITH TIME ZONE NOT NULL,
	round_type VARCHAR(16) NOT NULL,
	ruleset_version VARCHAR(64) NOT NULL,
	engine_version VARCHAR(32) NOT NULL,
	degraded BOOLEAN NOT NULL,
	request_hash VARCHAR(64) NOT NULL,
	idempotency_key VARCHAR(128) NOT NULL,
	lottery_seed_commit VARCHAR(64) NOT NULL,
	lottery_seed VARCHAR(128),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (round_id),
	CONSTRAINT ck_hm_pricing_round_request_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
	CONSTRAINT uq_hm_pricing_round_idempotency UNIQUE (tenant_id, idempotency_key),
	CONSTRAINT ck_hm_pricing_round_type CHECK (round_type IN ('realtime', 'day_ahead')),
	CONSTRAINT ck_hm_pricing_round_seed_commit CHECK (lottery_seed_commit ~ '^[0-9a-f]{64}$'),
	CONSTRAINT ck_hm_pricing_round_ruleset CHECK (char_length(ruleset_version) > 0),
	CONSTRAINT ck_hm_pricing_round_engine CHECK (char_length(engine_version) > 0),
	CONSTRAINT ck_hm_pricing_round_seed CHECK (lottery_seed IS NULL OR lottery_seed ~ '^[0-9a-f]{1,128}$')
)

;

CREATE INDEX ix_hm_pricing_rounds_start ON hypermesh_pricing_rounds (tenant_id, round_start);

CREATE INDEX ix_hm_pricing_rounds_tenant ON hypermesh_pricing_rounds (tenant_id);

ALTER TABLE "hypermesh_pricing_rounds" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_pricing_rounds" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_pricing_rounds" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_privilege_grants (
	grant_id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	site_id VARCHAR(128) NOT NULL,
	grant_schema VARCHAR(64) NOT NULL,
	incident_id UUID NOT NULL,
	trace_id UUID NOT NULL,
	requested_at TIMESTAMP WITH TIME ZONE NOT NULL,
	requested_by JSONB NOT NULL,
	reason_redacted VARCHAR(1000) NOT NULL,
	asks JSONB NOT NULL,
	rails_profile_requested VARCHAR(32),
	ttl_s_requested INTEGER NOT NULL,
	blast_radius VARCHAR(16) NOT NULL,
	status VARCHAR(16) NOT NULL,
	resolution JSONB,
	active_until TIMESTAMP WITH TIME ZONE,
	parent_grant_id UUID,
	ticket_id UUID,
	integrity JSONB,
	idempotency_key VARCHAR(128),
	PRIMARY KEY (grant_id)
)

;

CREATE INDEX ix_hm_privilege_grants_tenant ON hypermesh_privilege_grants (tenant_id);

CREATE INDEX ix_hm_privilege_grants_tenant_site ON hypermesh_privilege_grants (tenant_id, site_id);

CREATE INDEX ix_hm_privilege_grants_tenant_site_status ON hypermesh_privilege_grants (tenant_id, site_id, status);

CREATE UNIQUE INDEX uq_hm_privilege_grants_natural ON hypermesh_privilege_grants (tenant_id, site_id, incident_id, trace_id);

ALTER TABLE "hypermesh_privilege_grants" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_privilege_grants" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_privilege_grants" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_protection_approvals (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	mode VARCHAR(32) NOT NULL,
	binding JSONB NOT NULL,
	evidence_sha256 VARCHAR(64) NOT NULL,
	reviewed_by UUID NOT NULL,
	observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	reviewed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	revoked_at TIMESTAMP WITH TIME ZONE,
	revoked_by UUID,
	revocation_reason VARCHAR(256),
	PRIMARY KEY (id),
	CONSTRAINT ck_hm_protection_revocation CHECK ((revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL) OR (revoked_at IS NOT NULL AND revoked_by IS NOT NULL AND length(revocation_reason) > 0 AND revoked_at >= reviewed_at)),
	CONSTRAINT ck_hm_protection_mode CHECK (mode IN ('physical_memory', 'confidential_execution')),
	CONSTRAINT ck_hm_protection_digest CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
	CONSTRAINT ck_hm_protection_window CHECK (expires_at > observed_at AND expires_at <= observed_at + interval '24 hours' AND reviewed_at >= observed_at AND reviewed_at < expires_at)
)

;

CREATE INDEX ix_hm_protection_device ON hypermesh_protection_approvals (tenant_id, device_id, expires_at);

ALTER TABLE "hypermesh_protection_approvals" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_protection_approvals" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_protection_approvals" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_revoked_tickets (
	lease_id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	PRIMARY KEY (lease_id)
)

;

CREATE INDEX ix_hm_revoked_tickets_tenant ON hypermesh_revoked_tickets (tenant_id);

ALTER TABLE "hypermesh_revoked_tickets" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_revoked_tickets" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_revoked_tickets" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_safety_flags (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	gateway_id UUID NOT NULL,
	lease_id UUID NOT NULL,
	subject VARCHAR(256) NOT NULL,
	door VARCHAR(16) NOT NULL,
	category VARCHAR(32) NOT NULL,
	action VARCHAR(16) NOT NULL,
	rule_id VARCHAR(128) NOT NULL,
	classifier_version VARCHAR(64) NOT NULL,
	flagged_text TEXT NOT NULL,
	text_withheld BOOLEAN DEFAULT false NOT NULL,
	occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	review_closed_at TIMESTAMP WITH TIME ZONE,
	reviewed_by VARCHAR(256),
	review_outcome VARCHAR(32),
	PRIMARY KEY (id),
	CONSTRAINT ck_hypermesh_safety_flag_category CHECK (category IN ('csam', 'self_harm', 'malware_intrusion', 'violent_extremism')),
	CONSTRAINT ck_hypermesh_safety_flag_text CHECK (length(flagged_text) <= 16384),
	CONSTRAINT ck_hypermesh_safety_flag_door CHECK (door IN ('chat', 'ir')),
	CONSTRAINT ck_hypermesh_safety_flag_action CHECK (action IN ('allow', 'block')),
	CONSTRAINT ck_hypermesh_safety_flag_review CHECK ((review_closed_at IS NULL AND reviewed_by IS NULL AND review_outcome IS NULL) OR (review_closed_at IS NOT NULL AND reviewed_by IS NOT NULL AND review_outcome IN ('no_action', 'actioned', 'false_positive')))
)

;

CREATE INDEX ix_hypermesh_safety_flags_lease ON hypermesh_safety_flags (tenant_id, lease_id, created_at);

CREATE INDEX ix_hypermesh_safety_flags_open ON hypermesh_safety_flags (tenant_id, created_at);

CREATE INDEX ix_hypermesh_safety_flags_retention ON hypermesh_safety_flags (coalesce(review_closed_at, created_at));

ALTER TABLE "hypermesh_safety_flags" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_safety_flags" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_safety_flags" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_scorecards (
	certification_job_id UUID,
	environment_hash VARCHAR(71),
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	catalog_id VARCHAR(64) NOT NULL,
	class_id VARCHAR(64) NOT NULL,
	serial VARCHAR(128) NOT NULL,
	image_hash VARCHAR(128) NOT NULL,
	runtime VARCHAR(64) NOT NULL,
	prompt_pack VARCHAR(64) NOT NULL,
	image_digest VARCHAR(256),
	host_version VARCHAR(128),
	source_repo VARCHAR(256),
	source_commit VARCHAR(64),
	source_path VARCHAR(512),
	content_sha256 VARCHAR(64),
	sample_ms INTEGER,
	decode_tok_s FLOAT,
	sustained BOOLEAN NOT NULL,
	thermal_c FLOAT,
	recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_scorecard_device_catalog UNIQUE (tenant_id, device_id, catalog_id)
)

;

CREATE INDEX ix_hm_scorecards_tenant ON hypermesh_scorecards (tenant_id);

CREATE UNIQUE INDEX uq_hm_scorecard_content ON hypermesh_scorecards (content_sha256) WHERE content_sha256 IS NOT NULL;

CREATE UNIQUE INDEX uq_hm_scorecard_source ON hypermesh_scorecards (source_repo, source_commit, source_path) WHERE source_repo IS NOT NULL AND source_commit IS NOT NULL AND source_path IS NOT NULL;

ALTER TABLE "hypermesh_scorecards" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_scorecards" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_scorecards" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_self_use_members (
	tenant_id UUID NOT NULL,
	host_org_id UUID NOT NULL,
	member_subject UUID NOT NULL,
	granted_by UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (tenant_id, host_org_id, member_subject)
)

;

ALTER TABLE "hypermesh_self_use_members" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_self_use_members" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_self_use_members" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_site_tokens (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	site_id VARCHAR(128) NOT NULL,
	secret_hash VARCHAR(64) NOT NULL,
	credential_prefix VARCHAR(16),
	name VARCHAR(256),
	created_by_sub VARCHAR(512),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE,
	revoked_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id),
	CONSTRAINT uq_hm_site_tokens_secret_hash UNIQUE (secret_hash)
)

;

CREATE INDEX ix_hm_site_tokens_tenant ON hypermesh_site_tokens (tenant_id);

CREATE INDEX ix_hm_site_tokens_tenant_site ON hypermesh_site_tokens (tenant_id, site_id);

ALTER TABLE "hypermesh_site_tokens" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_site_tokens" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_site_tokens" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_sites (
	tenant_id UUID NOT NULL,
	site_id VARCHAR(128) NOT NULL,
	owner_org UUID,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (tenant_id, site_id)
)

;

ALTER TABLE "hypermesh_sites" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_sites" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_sites" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_tickets (
	lease_id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	assigned_gateway_id UUID NOT NULL,
	client_address VARCHAR(64) NOT NULL,
	status VARCHAR(32) NOT NULL,
	exp TIMESTAMP WITH TIME ZONE NOT NULL,
	ticket TEXT NOT NULL,
	purpose VARCHAR(32) NOT NULL,
	PRIMARY KEY (lease_id)
)

;

CREATE INDEX ix_hm_tickets_tenant ON hypermesh_tickets (tenant_id);

ALTER TABLE "hypermesh_tickets" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_tickets" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_tickets" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_tunnels (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	lease_id UUID,
	device_id UUID NOT NULL,
	assigned_gateway_id UUID,
	status VARCHAR(32) NOT NULL,
	endpoint VARCHAR(256) NOT NULL,
	server_public_key VARCHAR(128) NOT NULL,
	server_private_key VARCHAR(128),
	peer_public_key VARCHAR(128),
	peer_private_key VARCHAR(128),
	allowed_ips VARCHAR(64) NOT NULL,
	client_address VARCHAR(64) NOT NULL,
	ack_applied BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id)
)

;

CREATE INDEX ix_hm_tunnels_tenant ON hypermesh_tunnels (tenant_id);

ALTER TABLE "hypermesh_tunnels" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_tunnels" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_tunnels" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_violation_operations (
	tenant_id UUID NOT NULL,
	operation_id UUID NOT NULL,
	lease_id UUID NOT NULL,
	binding TEXT NOT NULL,
	completed_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (tenant_id, operation_id)
)

;

ALTER TABLE "hypermesh_violation_operations" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_violation_operations" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_violation_operations" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_cost_inputs (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID,
	class_id VARCHAR(64),
	capex_cents INTEGER NOT NULL,
	loaded_kw NUMERIC NOT NULL,
	tariff_cents_per_kwh INTEGER NOT NULL,
	overhead NUMERIC NOT NULL,
	residual NUMERIC NOT NULL,
	host_margin NUMERIC NOT NULL,
	processor_pct NUMERIC,
	processor_fixed_cents INTEGER,
	expected_hours_per_txn NUMERIC,
	source VARCHAR(64) NOT NULL,
	effective_from TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_hm_pricing_cost_scope CHECK ((device_id IS NOT NULL AND class_id IS NULL) OR (device_id IS NULL AND class_id IS NOT NULL)),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_pricing_cost_nonneg CHECK (capex_cents >= 0 AND tariff_cents_per_kwh >= 0 AND loaded_kw >= 0),
	CONSTRAINT ck_hm_pricing_cost_processor CHECK (processor_fixed_cents IS NULL OR processor_fixed_cents >= 0)
)

;

CREATE INDEX ix_hm_pricing_cost_class ON hypermesh_cost_inputs (tenant_id, class_id, effective_from);

CREATE INDEX ix_hm_pricing_cost_device ON hypermesh_cost_inputs (device_id);

CREATE INDEX ix_hm_pricing_cost_tenant ON hypermesh_cost_inputs (tenant_id);

ALTER TABLE "hypermesh_cost_inputs" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_cost_inputs" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_cost_inputs" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_device_health (
	device_id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	tunnel_state VARCHAR(32),
	last_sync_at TIMESTAMP WITH TIME ZONE,
	last_sync_error_class VARCHAR(64),
	last_sync_http_status INTEGER,
	handshake_age_s INTEGER,
	wg_pid INTEGER,
	wg_port INTEGER,
	lease_container_count INTEGER,
	build_commit VARCHAR(64),
	disk_free_bytes BIGINT,
	model_cache_hashes JSONB,
	model_cache_available_bytes BIGINT,
	model_cache_evictable_bytes BIGINT,
	received_at TIMESTAMP WITH TIME ZONE NOT NULL,
	sync_error_since TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (device_id),
	CONSTRAINT ck_hm_health_containers CHECK (lease_container_count IS NULL OR lease_container_count >= 0),
	CONSTRAINT ck_hm_health_cache_evictable CHECK (model_cache_evictable_bytes IS NULL OR model_cache_evictable_bytes >= 0),
	CONSTRAINT ck_hm_health_wg_pid CHECK (wg_pid IS NULL OR wg_pid >= 0),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_health_build_commit CHECK (build_commit IS NULL OR build_commit ~ '^[0-9a-f]{1,64}$'),
	CONSTRAINT ck_hm_health_http_status CHECK (last_sync_http_status IS NULL OR (last_sync_http_status >= 0 AND last_sync_http_status <= 599)),
	CONSTRAINT ck_hypermesh_health_cache_available CHECK (model_cache_available_bytes IS NULL OR model_cache_available_bytes >= 0),
	CONSTRAINT ck_hm_health_wg_port CHECK (wg_port IS NULL OR (wg_port >= 1 AND wg_port <= 65535)),
	CONSTRAINT ck_hm_health_disk_free CHECK (disk_free_bytes IS NULL OR disk_free_bytes >= 0),
	CONSTRAINT ck_hm_health_handshake CHECK (handshake_age_s IS NULL OR handshake_age_s >= 0)
)

;

CREATE INDEX ix_hm_device_health_tenant ON hypermesh_device_health (tenant_id);

ALTER TABLE "hypermesh_device_health" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_device_health" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_device_health" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_fleet_alerts (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	kind VARCHAR(32) NOT NULL,
	state VARCHAR(16) NOT NULL,
	first_seen TIMESTAMP WITH TIME ZONE NOT NULL,
	last_seen TIMESTAMP WITH TIME ZONE NOT NULL,
	resolved_at TIMESTAMP WITH TIME ZONE,
	detail VARCHAR(256),
	PRIMARY KEY (id),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_fleet_alert_state CHECK (state IN ('open', 'resolved')),
	CONSTRAINT ck_hm_fleet_alert_kind CHECK (kind IN ('heartbeat_stale', 'handshake_stale', 'tunnel_sync_failing', 'build_drift'))
)

;

CREATE INDEX ix_hm_fleet_alerts_device ON hypermesh_fleet_alerts (device_id);

CREATE INDEX ix_hm_fleet_alerts_tenant ON hypermesh_fleet_alerts (tenant_id);

CREATE UNIQUE INDEX uq_hm_fleet_alert_open ON hypermesh_fleet_alerts (device_id, kind) WHERE state = 'open';

ALTER TABLE "hypermesh_fleet_alerts" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_fleet_alerts" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_fleet_alerts" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_host_registrations (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	owner_sub VARCHAR(512) NOT NULL,
	host_org_id UUID NOT NULL,
	request JSONB NOT NULL,
	machine_identity JSONB,
	enrollment_event JSONB,
	event_forwarded_at TIMESTAMP WITH TIME ZONE,
	state VARCHAR(16) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	decided_at TIMESTAMP WITH TIME ZONE,
	device_id UUID,
	PRIMARY KEY (id),
	UNIQUE (device_id),
	CONSTRAINT ck_hm_registration_state CHECK (state IN ('pending', 'approved', 'denied', 'completed')),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id)
)

;

CREATE INDEX ix_hm_registration_outbox ON hypermesh_host_registrations (tenant_id, created_at, id) WHERE enrollment_event IS NOT NULL AND event_forwarded_at IS NULL;

CREATE INDEX ix_hm_registration_owner ON hypermesh_host_registrations (tenant_id, owner_sub);

ALTER TABLE "hypermesh_host_registrations" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_host_registrations" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_host_registrations" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_poll_claims (
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	token UUID NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (tenant_id, device_id),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE CASCADE
)

;

ALTER TABLE "hypermesh_model_poll_claims" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_poll_claims" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_poll_claims" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_model_validations (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	owner_sub VARCHAR(512) NOT NULL,
	revision_id UUID NOT NULL,
	request_id UUID NOT NULL,
	profile_id VARCHAR(64) NOT NULL,
	target JSONB NOT NULL,
	target_sha256 VARCHAR(64) NOT NULL,
	lab_job_id UUID NOT NULL,
	lab_device_id UUID NOT NULL,
	state VARCHAR(16) NOT NULL,
	evidence JSONB,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (lab_job_id),
	FOREIGN KEY(revision_id) REFERENCES hypermesh_model_revisions (id),
	FOREIGN KEY(lab_device_id) REFERENCES hypermesh_devices (id),
	CONSTRAINT ck_hm_validation_state CHECK (state IN ('planned', 'reported', 'revoked', 'expired')),
	CONSTRAINT uq_hm_validation_request UNIQUE (tenant_id, owner_sub, request_id)
)

;

CREATE INDEX ix_hm_validation_owner ON hypermesh_model_validations (tenant_id, owner_sub, revision_id);

CREATE INDEX ix_hm_validation_planned_device ON hypermesh_model_validations (tenant_id, lab_device_id, created_at, expires_at) WHERE state = 'planned';

ALTER TABLE "hypermesh_model_validations" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_model_validations" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_model_validations" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_orders (
	order_id VARCHAR(128) NOT NULL,
	tenant_id UUID NOT NULL,
	org_id VARCHAR(128) NOT NULL,
	pool_id VARCHAR(129) NOT NULL,
	rungs JSONB NOT NULL,
	tip_cents INTEGER NOT NULL,
	hours NUMERIC NOT NULL,
	pain JSONB,
	status VARCHAR(16) NOT NULL,
	prepay_ref VARCHAR(255),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (order_id),
	CONSTRAINT ck_hm_pricing_order_status CHECK (status IN ('open', 'filled', 'partial', 'unfilled', 'cancelled')),
	FOREIGN KEY(pool_id) REFERENCES hypermesh_pricing_pools (pool_id) ON DELETE RESTRICT,
	CONSTRAINT ck_hm_pricing_order_money CHECK (tip_cents >= 0 AND hours > 0)
)

;

CREATE INDEX ix_hm_pricing_orders_org ON hypermesh_orders (tenant_id, org_id);

CREATE INDEX ix_hm_pricing_orders_tenant ON hypermesh_orders (tenant_id);

ALTER TABLE "hypermesh_orders" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_orders" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_orders" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_pool_prices (
	round_id VARCHAR(128) NOT NULL,
	pool_id VARCHAR(129) NOT NULL,
	tenant_id UUID NOT NULL,
	base_cents INTEGER NOT NULL,
	next_base_cents INTEGER NOT NULL,
	floor_cents INTEGER,
	reserve_cents INTEGER NOT NULL,
	cap_cents INTEGER NOT NULL,
	utilization NUMERIC NOT NULL,
	demand_hours NUMERIC NOT NULL,
	supply_hours NUMERIC NOT NULL,
	supply_clamped BOOLEAN NOT NULL,
	reserve_source VARCHAR(64) NOT NULL,
	rationed BOOLEAN NOT NULL,
	boost_active BOOLEAN NOT NULL,
	boost_multiple NUMERIC NOT NULL,
	at_cap BOOLEAN NOT NULL,
	at_floor BOOLEAN NOT NULL,
	scarce BOOLEAN NOT NULL,
	org_cap_applied BOOLEAN NOT NULL,
	degraded BOOLEAN NOT NULL,
	ruleset_version VARCHAR(64) NOT NULL,
	boost JSONB NOT NULL,
	next_ema_cents INTEGER NOT NULL,
	trailing_state JSONB NOT NULL,
	supply_tiers JSONB,
	PRIMARY KEY (round_id, pool_id),
	CONSTRAINT ck_hm_pool_price_cents CHECK (base_cents >= 0 AND next_base_cents >= 0 AND reserve_cents >= 0 AND cap_cents >= 0 AND next_ema_cents >= 0 AND (floor_cents IS NULL OR floor_cents >= 0)),
	FOREIGN KEY(round_id) REFERENCES hypermesh_pricing_rounds (round_id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_pool_price_ruleset CHECK (char_length(ruleset_version) > 0),
	FOREIGN KEY(pool_id) REFERENCES hypermesh_pricing_pools (pool_id) ON DELETE CASCADE
)

;

CREATE INDEX ix_hm_pool_prices_tenant ON hypermesh_pool_prices (tenant_id);

ALTER TABLE "hypermesh_pool_prices" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_pool_prices" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_pool_prices" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_pricing_alerts (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	pool_id VARCHAR(129),
	device_id UUID,
	kind VARCHAR(32) NOT NULL,
	state VARCHAR(16) NOT NULL,
	first_seen TIMESTAMP WITH TIME ZONE NOT NULL,
	last_seen TIMESTAMP WITH TIME ZONE NOT NULL,
	resolved_at TIMESTAMP WITH TIME ZONE,
	detail VARCHAR(256),
	PRIMARY KEY (id),
	CONSTRAINT ck_hm_pricing_alert_scope CHECK (pool_id IS NOT NULL OR device_id IS NOT NULL),
	FOREIGN KEY(pool_id) REFERENCES hypermesh_pricing_pools (pool_id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_pricing_alert_kind CHECK (kind IN ('degraded_rounds', 'engine_unreachable')),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_pricing_alert_state CHECK (state IN ('open', 'resolved'))
)

;

CREATE INDEX ix_hm_pricing_alerts_tenant ON hypermesh_pricing_alerts (tenant_id);

CREATE UNIQUE INDEX uq_hm_pricing_alert_open_device ON hypermesh_pricing_alerts (tenant_id, device_id, kind) WHERE state = 'open' AND device_id IS NOT NULL;

CREATE UNIQUE INDEX uq_hm_pricing_alert_open_pool ON hypermesh_pricing_alerts (tenant_id, pool_id, kind) WHERE state = 'open' AND pool_id IS NOT NULL AND device_id IS NULL;

ALTER TABLE "hypermesh_pricing_alerts" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_pricing_alerts" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_pricing_alerts" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_fills (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	round_id VARCHAR(128) NOT NULL,
	order_id VARCHAR(128) NOT NULL,
	pool_id VARCHAR(129) NOT NULL,
	org_id VARCHAR(128) NOT NULL,
	rung_index INTEGER NOT NULL,
	hours NUMERIC NOT NULL,
	device_id UUID,
	lease_id UUID,
	pay_cents INTEGER NOT NULL,
	total_cents INTEGER NOT NULL,
	tip_cents INTEGER NOT NULL,
	lock_until TIMESTAMP WITH TIME ZONE NOT NULL,
	ruleset_version VARCHAR(64) NOT NULL,
	engine_version VARCHAR(32) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(lease_id) REFERENCES hypermesh_leases (id) ON DELETE SET NULL,
	FOREIGN KEY(pool_id) REFERENCES hypermesh_pricing_pools (pool_id) ON DELETE RESTRICT,
	CONSTRAINT ck_hm_pricing_fill_money CHECK (pay_cents >= 0 AND total_cents >= 0 AND tip_cents >= 0 AND hours > 0),
	FOREIGN KEY(round_id) REFERENCES hypermesh_pricing_rounds (round_id) ON DELETE CASCADE,
	CONSTRAINT ck_hm_pricing_fill_versions CHECK (char_length(ruleset_version) > 0 AND char_length(engine_version) > 0),
	CONSTRAINT uq_hm_pricing_fill_natural UNIQUE (round_id, order_id, pool_id, rung_index),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id) ON DELETE SET NULL,
	FOREIGN KEY(order_id) REFERENCES hypermesh_orders (order_id) ON DELETE CASCADE
)

;

CREATE INDEX ix_hm_pricing_fills_round ON hypermesh_fills (round_id);

CREATE INDEX ix_hm_pricing_fills_tenant ON hypermesh_fills (tenant_id);

ALTER TABLE "hypermesh_fills" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_fills" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_fills" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE TABLE hypermesh_onboarding_runs (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	device_id UUID NOT NULL,
	registration_id UUID NOT NULL,
	manifest JSONB NOT NULL,
	manifest_sha256 VARCHAR(64) NOT NULL,
	state VARCHAR(16) NOT NULL,
	evidence JSONB,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	completed_at TIMESTAMP WITH TIME ZONE,
	approved_by VARCHAR(512),
	approved_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(device_id) REFERENCES hypermesh_devices (id),
	FOREIGN KEY(registration_id) REFERENCES hypermesh_host_registrations (id),
	CONSTRAINT ck_hm_onboarding_state CHECK (state IN ('planned', 'passed', 'failed'))
)

;

CREATE INDEX ix_hm_onboarding_device ON hypermesh_onboarding_runs (tenant_id, device_id);

ALTER TABLE "hypermesh_onboarding_runs" ENABLE ROW LEVEL SECURITY; ALTER TABLE "hypermesh_onboarding_runs" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "hypermesh_onboarding_runs" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));


CREATE FUNCTION hypermesh_private_lease_pin_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.private_model IS NOT NULL AND (NEW.private_model IS NULL OR NEW.private_model != OLD.private_model) THEN
            RAISE EXCEPTION 'Private lease model pin is immutable';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER hypermesh_private_lease_pin_immutable
        BEFORE UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hypermesh_private_lease_pin_immutable();

CREATE OR REPLACE FUNCTION hm_guard_model_revision_delete() RETURNS trigger AS $$
        BEGIN
            IF OLD.state <> 'deleted' THEN
                RAISE EXCEPTION USING MESSAGE = 'model revision ' || OLD.id::text || ' has not finished storage cleanup', ERRCODE = 'restrict_violation';
            END IF;
            RETURN OLD;
        END $$ LANGUAGE plpgsql;

CREATE TRIGGER hm_model_revision_delete_guard BEFORE DELETE
        ON hypermesh_model_revisions FOR EACH ROW EXECUTE FUNCTION hm_guard_model_revision_delete();

CREATE FUNCTION hm_protection_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_TABLE_NAME = 'hypermesh_leases' THEN
        IF NEW.protection_policy_version <> OLD.protection_policy_version
           OR NEW.protection_requirements <> OLD.protection_requirements THEN
          RAISE EXCEPTION 'lease protection policy is immutable';
        END IF;
      ELSE
        IF (to_jsonb(NEW) - ARRAY['revoked_at','revoked_by','revocation_reason'])
           <> (to_jsonb(OLD) - ARRAY['revoked_at','revoked_by','revocation_reason'])
           OR (OLD.revoked_at IS NOT NULL AND to_jsonb(NEW) <> to_jsonb(OLD)) THEN
          RAISE EXCEPTION 'protection approval is immutable';
        END IF;
      END IF;
      RETURN NEW;
    END $$;

CREATE TRIGGER protection_immutable BEFORE UPDATE ON hypermesh_leases FOR EACH ROW EXECUTE FUNCTION hm_protection_immutable();

CREATE TRIGGER protection_immutable BEFORE UPDATE ON hypermesh_protection_approvals FOR EACH ROW EXECUTE FUNCTION hm_protection_immutable();

CREATE POLICY site_token_lookup_by_hash ON hypermesh_site_tokens FOR SELECT USING (secret_hash = nullif(current_setting('app.site_token_hash', true), ''));

CREATE FUNCTION hm_self_use_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF TG_OP = 'UPDATE' AND NEW.self_use IS DISTINCT FROM OLD.self_use THEN
            RAISE EXCEPTION 'Lease self-use mode cannot change';
        END IF;
        IF NEW.self_use AND (NEW.reserved_hours <> 1 OR NEW.purpose <> 'renter'
            OR NEW.billing_record_id IS NOT NULL OR COALESCE(NEW.gross_cents, 0) <> 0
            OR COALESCE(NEW.payment_amount_atoms, 0) <> 0 OR NEW.payment_test_credit_available) THEN
            RAISE EXCEPTION 'Self-use cannot charge or extend';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER self_use_immutable BEFORE INSERT OR UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hm_self_use_immutable();


CREATE POLICY safety_flag_retention_select ON hypermesh_safety_flags FOR SELECT USING (current_setting('app.safety_flag_retention',true) = 'on' AND coalesce(review_closed_at,created_at) < now() - interval '365 days');

CREATE POLICY safety_flag_retention_delete ON hypermesh_safety_flags FOR DELETE USING (current_setting('app.safety_flag_retention',true) = 'on' AND coalesce(review_closed_at,created_at) < now() - interval '365 days');


CREATE TABLE service_outbox (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    envelope jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz
);
CREATE INDEX service_outbox_pending ON service_outbox(created_at, id)
    WHERE delivered_at IS NULL;
ALTER TABLE service_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE service_outbox FORCE ROW LEVEL SECURITY;
CREATE POLICY service_outbox_tenant ON service_outbox
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);



CREATE TABLE event_inbox (
    event_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    envelope jsonb NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE event_inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE event_inbox FORCE ROW LEVEL SECURITY;
CREATE POLICY event_inbox_tenant ON event_inbox
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
