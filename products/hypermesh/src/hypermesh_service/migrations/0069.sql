-- Older, unbound keys remain ineligible for scoped authorization.
ALTER TABLE api_keys
    ADD COLUMN organization_id uuid,
    ADD COLUMN network_id text,
    ADD COLUMN scope_generation text,
    ADD COLUMN scope_manifest_sha256 text,
    ADD COLUMN expires_at timestamptz,
    ADD COLUMN issuance_id uuid,
    ADD FOREIGN KEY(tenant_id,organization_id) REFERENCES organizations(tenant_id,id);

CREATE UNIQUE INDEX api_keys_owner_issuance ON api_keys
    (tenant_id,organization_id,created_by_sub,issuance_id)
    WHERE issuance_id IS NOT NULL AND revoked_at IS NULL;
