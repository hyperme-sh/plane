-- Older, unbound keys remain ineligible for scoped authorization.
ALTER TABLE api_keys
    ADD COLUMN organization_id uuid,
    ADD COLUMN network_id text,
    ADD COLUMN scope_generation text,
    ADD COLUMN scope_manifest_sha256 text,
    ADD COLUMN expires_at timestamptz,
    ADD COLUMN issuance_id uuid,
    ADD CHECK (organization_id IS NULL OR (purpose='renter' AND scopes IS NOT NULL AND scopes='[]'::jsonb)),
    ADD FOREIGN KEY(tenant_id,organization_id) REFERENCES organizations(tenant_id,id);

CREATE UNIQUE INDEX api_keys_owner_issuance ON api_keys
    (tenant_id,organization_id,created_by_sub,issuance_id)
    WHERE issuance_id IS NOT NULL AND revoked_at IS NULL;

-- Gateway discovery has no tenant until a fingerprint is resolved.
-- Project only discovery facts, never the secret verifier or owner.
CREATE TABLE api_key_discovery (
    organization_id uuid NOT NULL,
    key_id uuid PRIMARY KEY REFERENCES api_keys(id) ON DELETE CASCADE,
    tenant_id uuid NOT NULL,
    fingerprint text NOT NULL UNIQUE,
    purpose text NOT NULL,
    revoked_at timestamptz,
    expires_at timestamptz
);
CREATE INDEX api_key_discovery_tenant ON api_key_discovery(tenant_id);

CREATE FUNCTION refresh_api_key_discovery() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM api_key_discovery WHERE key_id=NEW.id;
    IF NEW.organization_id IS NOT NULL AND NEW.key_fingerprint IS NOT NULL THEN
        INSERT INTO api_key_discovery VALUES
            (NEW.organization_id, NEW.id, NEW.tenant_id, NEW.key_fingerprint, NEW.purpose, NEW.revoked_at, NEW.expires_at);
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER api_key_discovery_change
AFTER INSERT OR UPDATE OF organization_id, key_fingerprint, tenant_id, purpose, revoked_at, expires_at
ON api_keys FOR EACH ROW EXECUTE FUNCTION refresh_api_key_discovery();
