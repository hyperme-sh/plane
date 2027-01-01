-- Derived Verification state only. No provider payloads or unmasked subjects.
CREATE TABLE verification_status (
    tenant_id uuid NOT NULL,
    member_id uuid NOT NULL,
    subject_digest text NOT NULL CHECK (subject_digest ~ '^[0-9a-f]{64}$'),
    revision bigint NOT NULL CHECK (revision > 0),
    identity_verified boolean NOT NULL,
    research_until bigint CHECK (research_until > 0),
    retired boolean NOT NULL,
    PRIMARY KEY (tenant_id, member_id),
    CHECK (NOT retired OR (NOT identity_verified AND research_until IS NULL))
);
REVOKE ALL ON verification_status FROM PUBLIC;
ALTER TABLE verification_status ENABLE ROW LEVEL SECURITY;
ALTER TABLE verification_status FORCE ROW LEVEL SECURITY;
CREATE POLICY verification_status_scope ON verification_status
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
