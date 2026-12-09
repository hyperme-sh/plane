-- Additive request partitions. Existing lease JSON is imported under its owner
-- lock on first use; immutable historical IDs never leave this table.
CREATE TABLE hypermesh_trusted_requests (
    tenant_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    batch_id uuid NOT NULL,
    state jsonb NOT NULL CHECK (jsonb_typeof(state)='object' AND octet_length(state::text)<=8388608),
    session jsonb NOT NULL CHECK (jsonb_typeof(session)='object'),
    disposition text NOT NULL CHECK (disposition IN ('active','recovered','disputed')),
    PRIMARY KEY (tenant_id,lease_id,batch_id),
    FOREIGN KEY (tenant_id,lease_id) REFERENCES hypermesh_leases(tenant_id,id) ON DELETE CASCADE
);
CREATE INDEX trusted_requests_active ON hypermesh_trusted_requests(tenant_id,lease_id)
WHERE disposition='active';
CREATE INDEX trusted_requests_pending ON hypermesh_trusted_requests(tenant_id,lease_id)
WHERE disposition!='recovered';
ALTER TABLE hypermesh_trusted_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_trusted_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_trusted_requests
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);

-- A pre-partition writer must not recreate archived IDs from the compact JSON.
-- New writers set this transaction-local marker after acquiring the lease lock.
CREATE FUNCTION guard_trusted_meter_writer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.state->>'request_storage'='partition-v1' OR
        (TG_OP='UPDATE' AND OLD.state->>'request_storage'='partition-v1'))
       AND current_setting('app.trusted_meter_writer',true) IS DISTINCT FROM 'partition-v1' THEN
        RAISE EXCEPTION 'Partitioned trusted meter requires compatible writer';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trusted_meter_writer BEFORE INSERT OR UPDATE ON hypermesh_trusted_meter
FOR EACH ROW EXECUTE FUNCTION guard_trusted_meter_writer();

-- Tenant capacity is an operator allocation, not a per-lease lifetime quota.
-- Reserve the maximum row size for active work so completion/archival can fit.
ALTER TABLE hypermesh_trusted_requests ADD CONSTRAINT trusted_session_size
CHECK (octet_length(session::text)<=65536);
CREATE TABLE hypermesh_trusted_capacity (
    tenant_id uuid PRIMARY KEY,
    used_bytes bigint NOT NULL DEFAULT 0 CHECK (used_bytes>=0),
    used_rows bigint NOT NULL DEFAULT 0 CHECK (used_rows>=0),
    max_bytes bigint NOT NULL DEFAULT 4294967296 CHECK (max_bytes>0),
    max_rows bigint NOT NULL DEFAULT 100000 CHECK (max_rows>0),
    window_start timestamptz NOT NULL DEFAULT clock_timestamp(),
    admissions integer NOT NULL DEFAULT 0,
    archives integer NOT NULL DEFAULT 0
);
ALTER TABLE hypermesh_trusted_capacity ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_trusted_capacity FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_trusted_capacity
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);

CREATE FUNCTION trusted_request_charge(row_state jsonb, row_session jsonb, disposition text)
RETURNS bigint LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN disposition='active' THEN 8388608+65536+1024
    ELSE octet_length(row_state::text)+octet_length(row_session::text)+1024 END::bigint;
$$;
CREATE FUNCTION bound_trusted_request_storage() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    tenant uuid;
    delta_bytes bigint := 0;
    delta_rows integer := 0;
    admitted integer := 0;
    archived integer := 0;
    capacity record;
BEGIN
    IF TG_OP='DELETE' THEN tenant := OLD.tenant_id; ELSE tenant := NEW.tenant_id; END IF;
    IF TG_OP='UPDATE' AND (NEW.tenant_id,NEW.lease_id,NEW.batch_id)
       IS DISTINCT FROM (OLD.tenant_id,OLD.lease_id,OLD.batch_id) THEN
        RAISE EXCEPTION 'trusted_request_identity_immutable';
    END IF;
    IF TG_OP!='INSERT' THEN
        delta_bytes := -trusted_request_charge(OLD.state,OLD.session,OLD.disposition);
        delta_rows := -1;
    END IF;
    IF TG_OP!='DELETE' THEN
        delta_bytes := delta_bytes + trusted_request_charge(NEW.state,NEW.session,NEW.disposition);
        delta_rows := delta_rows+1;
        IF TG_OP='INSERT' THEN admitted := 1; END IF;
        IF NEW.disposition='disputed' AND (TG_OP='INSERT' OR OLD.disposition!='disputed') THEN
            archived := 1;
        END IF;
    END IF;
    INSERT INTO hypermesh_trusted_capacity(tenant_id) VALUES (tenant)
    ON CONFLICT (tenant_id) DO NOTHING;
    SELECT * INTO capacity FROM hypermesh_trusted_capacity WHERE tenant_id=tenant FOR UPDATE;
    IF capacity.window_start + interval '60 seconds' <= clock_timestamp() THEN
        capacity.window_start := clock_timestamp();
        capacity.admissions := 0;
        capacity.archives := 0;
    END IF;
    IF capacity.used_bytes + delta_bytes > capacity.max_bytes OR
       capacity.used_rows + delta_rows > capacity.max_rows THEN
        RAISE EXCEPTION 'trusted_meter_storage_capacity';
    END IF;
    IF capacity.admissions+admitted > 600 OR capacity.archives+archived > 600 THEN
        RAISE EXCEPTION 'trusted_meter_rate_capacity';
    END IF;
    UPDATE hypermesh_trusted_capacity SET used_bytes=used_bytes+delta_bytes,
        used_rows=used_rows+delta_rows, window_start=capacity.window_start,
        admissions=capacity.admissions+admitted, archives=capacity.archives+archived
        WHERE tenant_id=tenant;
    IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
END;
$$;
CREATE TRIGGER trusted_request_capacity BEFORE INSERT OR UPDATE OR DELETE
ON hypermesh_trusted_requests FOR EACH ROW EXECUTE FUNCTION bound_trusted_request_storage();
