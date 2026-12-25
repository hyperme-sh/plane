-- Keep the deployed lengths while permitting the current SEA point encoding.
ALTER TABLE storage_media_objects
  DROP CONSTRAINT storage_media_objects_object_id_check,
  DROP CONSTRAINT storage_media_objects_owner_principal_check,
  ADD CHECK (object_id ~ '^media_p_([a-f0-9]{128}|[a-f0-9]{192})_[a-f0-9]{32}$'),
  ADD CHECK (owner_principal ~ '^([A-Za-z0-9_-]{43}[.][A-Za-z0-9_-]{43}|[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64})$');
ALTER TABLE storage_group_objects
  DROP CONSTRAINT storage_group_objects_set_id_check,
  DROP CONSTRAINT storage_group_objects_owner_principal_check,
  ADD CHECK (set_id ~ '^set_p_([a-f0-9]{128}|[a-f0-9]{192})_[a-f0-9]{32}$'),
  ADD CHECK (owner_principal ~ '^([A-Za-z0-9_-]{43}[.][A-Za-z0-9_-]{43}|[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64})$');

-- A provider tombstone is permanent. Fence its last reference before Storage
-- touches the provider, including across a lost HTTP response or process exit.
CREATE TABLE storage_retired_payloads (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    family text NOT NULL CHECK (family IN ('media','group')),
    provider_location text NOT NULL CHECK (provider_location ~ '^[a-f0-9]{64}$'),
    kind text NOT NULL CHECK (kind IN ('ciphertext','wrap')),
    digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
    PRIMARY KEY (tenant_id,family,provider_location,kind,digest)
);
ALTER TABLE storage_retired_payloads ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_retired_payloads FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_retired_payloads_scope ON storage_retired_payloads
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);

-- Immutable browser object IDs and conditional record revisions occupy
-- independent slots. A retry can increase the charge but never reduce it.
CREATE TABLE storage_browser_reservations (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    owner_principal text NOT NULL CHECK (owner_principal ~ '^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$'),
    slot text NOT NULL CHECK (slot ~ '^[a-f0-9]{64}$'),
    byte_length integer NOT NULL CHECK (byte_length BETWEEN 1 AND 67108864),
    PRIMARY KEY (tenant_id, owner_principal, slot)
);
ALTER TABLE storage_browser_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_browser_reservations FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_browser_reservations_scope ON storage_browser_reservations
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
