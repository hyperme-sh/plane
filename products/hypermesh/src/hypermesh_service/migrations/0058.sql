-- Adapted for Plane from hyperme-sh/controlplane-db storage-schema/002 through 007.
-- Copyright 2026 Fyber Labs, Apache-2.0.

-- Metadata only; ciphertext remains in the configured private provider.
CREATE TABLE storage_media_objects (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    object_id text NOT NULL CHECK (object_id ~ '^media_p_[a-f0-9]{128}_[a-f0-9]{32}$'),
    owner_principal text NOT NULL CHECK (owner_principal ~ '^[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}$'),
    issuer_id uuid NOT NULL CHECK (issuer_id <> '00000000-0000-0000-0000-000000000000'),
    policy_digest text NOT NULL CHECK (policy_digest ~ '^[a-f0-9]{64}$'),
    ownership_digest text NOT NULL CHECK (ownership_digest ~ '^[a-f0-9]{64}$'),
    issued_at bigint NOT NULL CHECK (issued_at BETWEEN 0 AND 9007199254740991),
    expires_at bigint NOT NULL CHECK (expires_at BETWEEN 0 AND 9007199254740991),
    source_id uuid NOT NULL CHECK (source_id <> '00000000-0000-0000-0000-000000000000'),
    allocation_id uuid NOT NULL CHECK (allocation_id <> '00000000-0000-0000-0000-000000000000'),
    phase smallint NOT NULL DEFAULT 0 CHECK (phase IN (0,1,2)),
    deletion_command text CHECK (deletion_command ~ '^[a-f0-9]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (expires_at>issued_at AND expires_at-issued_at<=300),
    PRIMARY KEY (tenant_id,object_id),
    UNIQUE (tenant_id,allocation_id),
    UNIQUE (tenant_id,deletion_command),
    CHECK ((phase=0 AND deletion_command IS NULL) OR (phase IN (1,2) AND deletion_command IS NOT NULL))
);
CREATE TABLE storage_media_refs (
    tenant_id uuid NOT NULL,
    object_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('ciphertext','wrap')),
    digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
    byte_length bigint NOT NULL,
    PRIMARY KEY (tenant_id,object_id,kind,digest),
    FOREIGN KEY (tenant_id,object_id) REFERENCES storage_media_objects(tenant_id,object_id),
    CHECK ((kind='ciphertext' AND byte_length BETWEEN 33 AND 67108864)
        OR (kind='wrap' AND byte_length BETWEEN 1 AND 65536))
);
CREATE UNIQUE INDEX storage_media_one_ciphertext ON storage_media_refs(tenant_id,object_id) WHERE kind='ciphertext';
CREATE INDEX storage_media_digest_refs ON storage_media_refs(tenant_id,kind,digest);
CREATE INDEX storage_media_owner_objects ON storage_media_objects(tenant_id,owner_principal,phase);
CREATE FUNCTION storage_media_object_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Media changes require read committed isolation';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.phase<>0 OR NEW.deletion_command IS NOT NULL THEN RAISE EXCEPTION 'Media objects start active'; END IF;
        RETURN NEW;
    END IF;
    IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Media retirement markers are permanent'; END IF;
    IF ROW(NEW.tenant_id,NEW.object_id,NEW.owner_principal,NEW.source_id,NEW.allocation_id,NEW.issuer_id,NEW.policy_digest,NEW.ownership_digest,NEW.issued_at,NEW.expires_at,NEW.created_at)
        IS DISTINCT FROM ROW(OLD.tenant_id,OLD.object_id,OLD.owner_principal,OLD.source_id,OLD.allocation_id,OLD.issuer_id,OLD.policy_digest,OLD.ownership_digest,OLD.issued_at,OLD.expires_at,OLD.created_at)
        OR NOT (NEW.phase=OLD.phase OR NEW.phase=OLD.phase+1)
        OR (OLD.deletion_command IS NOT NULL AND NEW.deletion_command IS DISTINCT FROM OLD.deletion_command)
    THEN RAISE EXCEPTION 'Invalid media object transition'; END IF;
    IF NEW.phase=2 AND EXISTS (SELECT 1 FROM storage_media_refs WHERE tenant_id=NEW.tenant_id AND object_id=NEW.object_id)
    THEN RAISE EXCEPTION 'Media references remain'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_media_object_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_media_objects
FOR EACH ROW EXECUTE FUNCTION storage_media_object_transition();
CREATE FUNCTION storage_media_ref_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE target record; held_phase smallint;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Media changes require read committed isolation';
    END IF;
    IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'Media references are immutable'; END IF;
    IF TG_OP='DELETE' THEN target:=OLD; ELSE target:=NEW; END IF;
    SELECT phase INTO held_phase FROM storage_media_objects
        WHERE tenant_id=target.tenant_id AND object_id=target.object_id FOR UPDATE;
    IF (TG_OP='INSERT' AND held_phase IS DISTINCT FROM 0) OR (TG_OP='DELETE' AND held_phase IS DISTINCT FROM 1)
    THEN RAISE EXCEPTION 'Media object phase refuses reference change'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_media_ref_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_media_refs
FOR EACH ROW EXECUTE FUNCTION storage_media_ref_transition();
ALTER TABLE storage_media_objects ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_media_objects FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_media_objects_scope ON storage_media_objects
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
ALTER TABLE storage_media_refs ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_media_refs FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_media_refs_scope ON storage_media_refs
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION storage_media_object_transition(),storage_media_ref_transition() FROM PUBLIC;

-- Provider location is metadata, never a credential or a caller-selected URL.
CREATE TABLE storage_media_locations (
    tenant_id uuid NOT NULL,
    object_id text NOT NULL,
    provider_location text NOT NULL CHECK (provider_location ~ '^[a-f0-9]{64}$'),
    PRIMARY KEY (tenant_id,object_id),
    FOREIGN KEY (tenant_id,object_id) REFERENCES storage_media_objects(tenant_id,object_id)
);
CREATE FUNCTION storage_media_location_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE held_phase smallint;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Media changes require read committed isolation';
    END IF;
    IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Media provider bindings are permanent'; END IF;
    SELECT phase INTO held_phase FROM storage_media_objects
        WHERE tenant_id=NEW.tenant_id AND object_id=NEW.object_id FOR UPDATE;
    IF held_phase IS DISTINCT FROM 0 OR EXISTS (
        SELECT 1 FROM storage_media_refs WHERE tenant_id=NEW.tenant_id AND object_id=NEW.object_id)
    THEN RAISE EXCEPTION 'Existing media requires explicit provider reconciliation'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_media_location_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_media_locations
FOR EACH ROW EXECUTE FUNCTION storage_media_location_transition();
ALTER TABLE storage_media_locations ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_media_locations FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_media_locations_scope ON storage_media_locations
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION storage_media_location_transition() FROM PUBLIC;

-- Metadata only; ciphertext remains in the configured private provider.
CREATE TABLE storage_group_objects (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    set_id text NOT NULL CHECK (set_id ~ '^set_p_[a-f0-9]{128}_[a-f0-9]{32}$'),
    predicate text NOT NULL CHECK (predicate IN ('same-group','named-circle')),
    owner_principal text NOT NULL CHECK (owner_principal ~ '^[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}$'),
    issuer_id uuid NOT NULL CHECK (issuer_id <> '00000000-0000-0000-0000-000000000000'),
    policy_digest text NOT NULL CHECK (policy_digest ~ '^[a-f0-9]{64}$'),
    creation_digest text NOT NULL CHECK (creation_digest ~ '^[a-f0-9]{64}$'),
    issued_at bigint NOT NULL CHECK (issued_at BETWEEN 0 AND 9007199254740991),
    expires_at bigint NOT NULL CHECK (expires_at BETWEEN 0 AND 9007199254740991),
    source_id uuid NOT NULL CHECK (source_id <> '00000000-0000-0000-0000-000000000000'),
    allocation_id uuid NOT NULL CHECK (allocation_id <> '00000000-0000-0000-0000-000000000000'),
    phase smallint NOT NULL DEFAULT 0 CHECK (phase IN (0,1,2)),
    deletion_command text CHECK (deletion_command ~ '^[a-f0-9]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (expires_at>issued_at AND expires_at-issued_at<=300),
    PRIMARY KEY (tenant_id,set_id),
    UNIQUE (tenant_id,allocation_id),
    UNIQUE (tenant_id,deletion_command),
    CHECK ((phase=0 AND deletion_command IS NULL) OR (phase IN (1,2) AND deletion_command IS NOT NULL))
);
CREATE TABLE storage_group_refs (
    tenant_id uuid NOT NULL,
    set_id text NOT NULL,
    digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
    byte_length bigint NOT NULL,
    PRIMARY KEY (tenant_id,set_id,digest),
    FOREIGN KEY (tenant_id,set_id) REFERENCES storage_group_objects(tenant_id,set_id),
    CHECK (byte_length BETWEEN 1 AND 65536)
);
CREATE INDEX storage_group_digest_refs ON storage_group_refs(tenant_id,digest);
CREATE INDEX storage_group_owner_objects ON storage_group_objects(tenant_id,owner_principal,phase);
CREATE FUNCTION storage_group_object_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Group storage requires read committed isolation';
    END IF;
    IF TG_OP='INSERT' THEN
        PERFORM id FROM tenants WHERE id=NEW.tenant_id FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Group tenant unavailable' USING ERRCODE='42501'; END IF;
        IF (SELECT count(*) FROM storage_group_objects WHERE tenant_id=NEW.tenant_id AND phase<>2)>=64
        THEN RAISE EXCEPTION 'Group allocation capacity'; END IF;
        IF NEW.phase<>0 OR NEW.deletion_command IS NOT NULL THEN RAISE EXCEPTION 'Group objects start active'; END IF;
        RETURN NEW;
    END IF;
    IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Group retirement markers are permanent'; END IF;
    IF ROW(NEW.tenant_id,NEW.set_id,NEW.predicate,NEW.owner_principal,NEW.source_id,NEW.allocation_id,NEW.issuer_id,NEW.policy_digest,NEW.creation_digest,NEW.issued_at,NEW.expires_at,NEW.created_at)
        IS DISTINCT FROM ROW(OLD.tenant_id,OLD.set_id,OLD.predicate,OLD.owner_principal,OLD.source_id,OLD.allocation_id,OLD.issuer_id,OLD.policy_digest,OLD.creation_digest,OLD.issued_at,OLD.expires_at,OLD.created_at)
        OR NOT (NEW.phase=OLD.phase OR NEW.phase=OLD.phase+1)
        OR (OLD.deletion_command IS NOT NULL AND NEW.deletion_command IS DISTINCT FROM OLD.deletion_command)
    THEN RAISE EXCEPTION 'Invalid group object transition'; END IF;
    IF NEW.phase=2 AND EXISTS (SELECT 1 FROM storage_group_refs WHERE tenant_id=NEW.tenant_id AND set_id=NEW.set_id)
    THEN RAISE EXCEPTION 'Group references remain'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_group_object_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_group_objects
FOR EACH ROW EXECUTE FUNCTION storage_group_object_transition();
CREATE FUNCTION storage_group_ref_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE target record; held_phase smallint;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Group storage requires read committed isolation';
    END IF;
    IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'Group references are immutable'; END IF;
    IF TG_OP='DELETE' THEN target:=OLD; ELSE target:=NEW; END IF;
    SELECT phase INTO held_phase FROM storage_group_objects
        WHERE tenant_id=target.tenant_id AND set_id=target.set_id FOR UPDATE;
    IF (TG_OP='INSERT' AND held_phase IS DISTINCT FROM 0) OR (TG_OP='DELETE' AND held_phase IS DISTINCT FROM 1)
    THEN RAISE EXCEPTION 'Group object phase refuses reference change'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    IF (SELECT count(*) FROM storage_group_refs WHERE tenant_id=NEW.tenant_id AND set_id=NEW.set_id)>=4096
    THEN RAISE EXCEPTION 'Group wrap capacity'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_group_ref_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_group_refs
FOR EACH ROW EXECUTE FUNCTION storage_group_ref_transition();
ALTER TABLE storage_group_objects ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_group_objects FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_group_objects_scope ON storage_group_objects
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
ALTER TABLE storage_group_refs ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_group_refs FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_group_refs_scope ON storage_group_refs
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION storage_group_object_transition(),storage_group_ref_transition() FROM PUBLIC;

-- Provider location is metadata, never a credential or a caller-selected URL.
CREATE TABLE storage_group_locations (
    tenant_id uuid NOT NULL,
    set_id text NOT NULL,
    provider_location text NOT NULL CHECK (provider_location ~ '^[a-f0-9]{64}$'),
    PRIMARY KEY (tenant_id,set_id),
    FOREIGN KEY (tenant_id,set_id) REFERENCES storage_group_objects(tenant_id,set_id)
);
CREATE FUNCTION storage_group_location_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE held_phase smallint;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Group storage requires read committed isolation';
    END IF;
    IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Group provider bindings are permanent'; END IF;
    SELECT phase INTO held_phase FROM storage_group_objects
        WHERE tenant_id=NEW.tenant_id AND set_id=NEW.set_id FOR UPDATE;
    IF held_phase IS DISTINCT FROM 0 OR EXISTS (
        SELECT 1 FROM storage_group_refs WHERE tenant_id=NEW.tenant_id AND set_id=NEW.set_id)
    THEN RAISE EXCEPTION 'Existing group requires explicit provider reconciliation'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER storage_group_location_guard BEFORE INSERT OR UPDATE OR DELETE ON storage_group_locations
FOR EACH ROW EXECUTE FUNCTION storage_group_location_transition();
ALTER TABLE storage_group_locations ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_group_locations FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_group_locations_scope ON storage_group_locations
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION storage_group_location_transition() FROM PUBLIC;

-- Private streaming metadata. Policies default to disabled.
CREATE TABLE stream_policies (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    daily_bytes bigint NOT NULL CHECK (daily_bytes BETWEEN 391000 AND 1099511627776),
    generation uuid NOT NULL CHECK (generation <> '00000000-0000-0000-0000-000000000000'),
    enabled boolean NOT NULL DEFAULT false
);
CREATE TABLE stream_sessions (
    tenant_id uuid NOT NULL REFERENCES stream_policies(tenant_id),
    reservation_id uuid NOT NULL,
    generation uuid NOT NULL,
    room text NOT NULL CHECK (length(room) BETWEEN 1 AND 512),
    principal text NOT NULL CHECK (length(principal) BETWEEN 1 AND 256),
    action text NOT NULL CHECK (action IN ('publish','read')),
    source_ip inet NOT NULL,
    token_hash text NOT NULL CHECK (token_hash ~ '^[a-f0-9]{64}$'),
    path text NOT NULL CHECK (path ~ '^stream/[a-f0-9]{32}/[a-f0-9]{32}$'),
    issued_at bigint NOT NULL,
    expires_at bigint NOT NULL,
    reserved_bytes bigint NOT NULL,
    phase smallint NOT NULL DEFAULT 0 CHECK (phase IN (0,1,2)),
    media_session uuid,
    PRIMARY KEY (tenant_id,reservation_id),
    UNIQUE (tenant_id,token_hash),
    UNIQUE (tenant_id,media_session),
    CHECK (issued_at >= 0 AND expires_at>issued_at AND expires_at-issued_at<=3600),
    CHECK (issued_at/86400=(expires_at-1)/86400),
    CHECK (reserved_bytes=(expires_at-issued_at)*391000),
    CHECK ((phase=0 AND media_session IS NULL) OR phase=2 OR (phase=1 AND media_session IS NOT NULL))
);
CREATE INDEX stream_session_capacity ON stream_sessions(tenant_id,phase,room,action);
CREATE INDEX stream_session_daily ON stream_sessions(tenant_id,issued_at);
CREATE FUNCTION stream_session_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE policy record;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Stream reservations require read committed isolation';
    END IF;
    PERFORM id FROM tenants WHERE id=NEW.tenant_id FOR UPDATE;
    SELECT * INTO policy FROM stream_policies WHERE tenant_id=NEW.tenant_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'Stream tenant unavailable'; END IF;
    IF TG_OP='UPDATE' THEN
        IF ROW(NEW.tenant_id,NEW.reservation_id,NEW.generation,NEW.room,NEW.principal,NEW.action,NEW.source_ip,NEW.token_hash,NEW.path,NEW.issued_at,NEW.expires_at,NEW.reserved_bytes)
            IS DISTINCT FROM ROW(OLD.tenant_id,OLD.reservation_id,OLD.generation,OLD.room,OLD.principal,OLD.action,OLD.source_ip,OLD.token_hash,OLD.path,OLD.issued_at,OLD.expires_at,OLD.reserved_bytes)
            OR NOT (NEW.phase=OLD.phase OR (OLD.phase=0 AND NEW.phase IN (1,2)) OR (OLD.phase=1 AND NEW.phase=2))
            OR (OLD.media_session IS NOT NULL AND NEW.media_session IS DISTINCT FROM OLD.media_session)
            OR (NEW.phase=OLD.phase AND NEW.media_session IS DISTINCT FROM OLD.media_session)
        THEN RAISE EXCEPTION 'Invalid stream transition'; END IF;
        IF NEW.phase=1 AND (NOT policy.enabled OR NEW.generation<>policy.generation OR NEW.expires_at<=extract(epoch FROM clock_timestamp()))
        THEN RAISE EXCEPTION 'Stream policy expired'; END IF;
        RETURN NEW;
    END IF;
    IF NOT policy.enabled OR NEW.generation<>policy.generation OR NEW.phase<>0 OR NEW.media_session IS NOT NULL
        OR abs(NEW.issued_at-extract(epoch FROM clock_timestamp()))>2
    THEN RAISE EXCEPTION 'Stream policy unavailable'; END IF;
    IF (SELECT count(*) FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase<>2)>=22
        OR (SELECT count(*) FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase<>2 AND source_ip=NEW.source_ip)>=11
    THEN RAISE EXCEPTION 'Stream session capacity'; END IF;
    IF NEW.action='publish' THEN
        IF EXISTS(SELECT 1 FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase<>2 AND room=NEW.room AND action='publish')
            OR (SELECT count(*) FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase<>2 AND action='publish')>=2
        THEN RAISE EXCEPTION 'Stream publisher capacity'; END IF;
    ELSE
        IF NOT EXISTS(SELECT 1 FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase=1 AND room=NEW.room AND action='publish' AND path=NEW.path AND generation=NEW.generation AND expires_at>=NEW.expires_at)
            OR (SELECT count(*) FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND phase<>2 AND room=NEW.room AND action='read')>=10
        THEN RAISE EXCEPTION 'Stream reader capacity'; END IF;
    END IF;
    IF COALESCE((SELECT sum(reserved_bytes) FROM stream_sessions WHERE tenant_id=NEW.tenant_id AND issued_at/86400=NEW.issued_at/86400),0)+NEW.reserved_bytes>policy.daily_bytes
    THEN RAISE EXCEPTION 'Stream daily capacity'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER stream_session_guard BEFORE INSERT OR UPDATE ON stream_sessions
FOR EACH ROW EXECUTE FUNCTION stream_session_transition();
ALTER TABLE stream_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE stream_policies FORCE ROW LEVEL SECURITY;
CREATE POLICY stream_policies_scope ON stream_policies
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
ALTER TABLE stream_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE stream_sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY stream_sessions_scope ON stream_sessions
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION stream_session_transition() FROM PUBLIC;

-- Aggregate company egress accounting.
CREATE TABLE wire_policies (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    daily_bytes bigint NOT NULL CHECK (daily_bytes BETWEEN 1 AND 32000000000),
    generation uuid NOT NULL CHECK (generation <> '00000000-0000-0000-0000-000000000000'),
    enabled boolean NOT NULL DEFAULT false
);
CREATE TABLE wire_reservations (
    tenant_id uuid NOT NULL REFERENCES wire_policies(tenant_id),
    reservation_id uuid NOT NULL,
    generation uuid NOT NULL,
    consumer uuid NOT NULL,
    purpose text NOT NULL CHECK (purpose IN ('turn','mediamtx')),
    issued_at bigint NOT NULL,
    expires_at bigint NOT NULL,
    reserved_bytes bigint NOT NULL CHECK (reserved_bytes BETWEEN 1 AND 32000000000),
    claimed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id,reservation_id),
    CHECK (issued_at >= 0 AND expires_at > issued_at AND expires_at-issued_at <= 60),
    CHECK (issued_at/86400=(expires_at-1)/86400)
);
CREATE INDEX wire_daily_budget ON wire_reservations(tenant_id,issued_at);
CREATE FUNCTION wire_reservation_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE policy record;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Wire accounting requires read committed isolation';
    END IF;
    PERFORM id FROM tenants WHERE id=NEW.tenant_id FOR UPDATE;
    SELECT * INTO policy FROM wire_policies WHERE tenant_id=NEW.tenant_id;
    IF NOT FOUND OR NOT policy.enabled OR NEW.generation<>policy.generation
        OR NEW.expires_at<=extract(epoch FROM clock_timestamp())
        OR NEW.issued_at>extract(epoch FROM clock_timestamp())
    THEN RAISE EXCEPTION 'Wire policy unavailable'; END IF;
    IF TG_OP='UPDATE' THEN
        IF ROW(NEW.tenant_id,NEW.reservation_id,NEW.generation,NEW.consumer,NEW.purpose,NEW.issued_at,NEW.expires_at,NEW.reserved_bytes)
            IS DISTINCT FROM ROW(OLD.tenant_id,OLD.reservation_id,OLD.generation,OLD.consumer,OLD.purpose,OLD.issued_at,OLD.expires_at,OLD.reserved_bytes)
            OR OLD.claimed OR NOT NEW.claimed
        THEN RAISE EXCEPTION 'Wire claim already consumed or changed'; END IF;
        RETURN NEW;
    END IF;
    IF NEW.claimed OR abs(NEW.issued_at-extract(epoch FROM clock_timestamp()))>2
    THEN RAISE EXCEPTION 'Wire reservation unavailable'; END IF;
    -- No partition by service, consumer, region or generation. Retain all charges.
    IF COALESCE((SELECT sum(reserved_bytes) FROM wire_reservations
        WHERE tenant_id=NEW.tenant_id AND issued_at/86400=NEW.issued_at/86400),0)
        + NEW.reserved_bytes > policy.daily_bytes
    THEN RAISE EXCEPTION 'Aggregate wire budget exhausted'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER wire_guard BEFORE INSERT OR UPDATE ON wire_reservations
FOR EACH ROW EXECUTE FUNCTION wire_reservation_guard();
ALTER TABLE wire_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE wire_policies FORCE ROW LEVEL SECURITY;
CREATE POLICY wire_policy_scope ON wire_policies
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
ALTER TABLE wire_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE wire_reservations FORCE ROW LEVEL SECURITY;
CREATE POLICY wire_reservation_scope ON wire_reservations
USING (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id=NULLIF(current_setting('app.current_tenant_id',true),'')::uuid);
REVOKE ALL ON FUNCTION wire_reservation_guard() FROM PUBLIC;


CREATE FUNCTION storage_retain_charges() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Storage charges cannot be removed';
END $$;
CREATE TRIGGER retain_stream_charges BEFORE DELETE OR TRUNCATE ON stream_sessions
FOR EACH STATEMENT EXECUTE FUNCTION storage_retain_charges();
CREATE TRIGGER retain_wire_charges BEFORE DELETE OR TRUNCATE ON wire_reservations
FOR EACH STATEMENT EXECUTE FUNCTION storage_retain_charges();
REVOKE ALL ON FUNCTION storage_retain_charges() FROM PUBLIC;
