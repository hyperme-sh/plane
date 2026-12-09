-- Apply after shared-host-capacity.sql as the existing capacity schema owner.
-- Grant new functions only to the participant roles that dispatch certification.
BEGIN;
ALTER TABLE host_capacity.reservation
    ADD COLUMN work_kind text NOT NULL DEFAULT 'lease'
        CHECK (work_kind IN ('lease', 'certification'));
ALTER TABLE host_capacity.reservation DROP CONSTRAINT reservation_pkey;
ALTER TABLE host_capacity.reservation
    ADD PRIMARY KEY (login_role, tenant_id, device_id, work_kind, lease_id);

CREATE OR REPLACE FUNCTION host_capacity.reserve(p_tenant uuid, p_device uuid, p_lease uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_slot uuid;
    v_existing host_capacity.reservation%ROWTYPE;
BEGIN
    SELECT p.slot_id INTO STRICT v_slot FROM host_capacity.participant p
      WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
      FOR SHARE;
    PERFORM 1 FROM host_capacity.slot s WHERE s.id = v_slot FOR UPDATE;
    SELECT * INTO v_existing FROM host_capacity.reservation r
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant
        AND r.device_id = p_device AND r.lease_id = p_lease AND r.work_kind = 'lease';
    IF FOUND THEN
        RETURN v_existing.slot_id = v_slot AND v_existing.released_at IS NULL;
    END IF;
    INSERT INTO host_capacity.reservation (slot_id, login_role, tenant_id, device_id, lease_id)
      VALUES (v_slot, session_user, p_tenant, p_device, p_lease)
      ON CONFLICT (slot_id) WHERE released_at IS NULL DO NOTHING;
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION host_capacity.owns(p_tenant uuid, p_device uuid, p_lease uuid)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM host_capacity.reservation r JOIN host_capacity.participant p
          ON p.login_role = r.login_role AND p.tenant_id = r.tenant_id
             AND p.device_id = r.device_id AND p.slot_id = r.slot_id
        WHERE r.login_role = session_user AND r.tenant_id = p_tenant
          AND r.device_id = p_device AND r.lease_id = p_lease AND r.work_kind = 'lease' AND r.released_at IS NULL
    );
$$;

CREATE OR REPLACE FUNCTION host_capacity.pending(p_tenant uuid)
RETURNS TABLE (device_id uuid, lease_id uuid) LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT r.device_id, r.lease_id FROM host_capacity.reservation r
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant AND r.work_kind = 'lease' AND r.released_at IS NULL;
$$;

CREATE OR REPLACE FUNCTION host_capacity.release(p_tenant uuid, p_device uuid, p_lease uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_slot uuid;
BEGIN
    SELECT p.slot_id INTO STRICT v_slot FROM host_capacity.participant p
      WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
      FOR SHARE;
    PERFORM 1 FROM host_capacity.slot s WHERE s.id = v_slot FOR UPDATE;
    UPDATE host_capacity.reservation r SET released_at = clock_timestamp()
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant
        AND r.device_id = p_device AND r.lease_id = p_lease AND r.work_kind = 'lease'
        AND r.slot_id = v_slot AND r.released_at IS NULL;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION host_capacity.reserve_certification(p_tenant uuid, p_device uuid, p_run uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_slot uuid;
    v_existing host_capacity.reservation%ROWTYPE;
BEGIN
    SELECT p.slot_id INTO STRICT v_slot FROM host_capacity.participant p
      WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
      FOR SHARE;
    PERFORM 1 FROM host_capacity.slot s WHERE s.id = v_slot FOR UPDATE;
    SELECT * INTO v_existing FROM host_capacity.reservation r
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant
        AND r.device_id = p_device AND r.lease_id = p_run AND r.work_kind = 'certification';
    IF FOUND THEN
        RETURN v_existing.slot_id = v_slot AND v_existing.released_at IS NULL;
    END IF;
    INSERT INTO host_capacity.reservation (slot_id, login_role, tenant_id, device_id, lease_id, work_kind)
      VALUES (v_slot, session_user, p_tenant, p_device, p_run, 'certification')
      ON CONFLICT (slot_id) WHERE released_at IS NULL DO NOTHING;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION host_capacity.owns_certification(p_tenant uuid, p_device uuid, p_run uuid)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM host_capacity.reservation r JOIN host_capacity.participant p
          ON p.login_role = r.login_role AND p.tenant_id = r.tenant_id
             AND p.device_id = r.device_id AND p.slot_id = r.slot_id
        WHERE r.login_role = session_user AND r.tenant_id = p_tenant
          AND r.device_id = p_device AND r.lease_id = p_run AND r.work_kind = 'certification' AND r.released_at IS NULL
    );
$$;

CREATE FUNCTION host_capacity.pending_certification(p_tenant uuid)
RETURNS TABLE (device_id uuid, run_id uuid) LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT r.device_id, r.lease_id FROM host_capacity.reservation r
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant AND r.work_kind = 'certification' AND r.released_at IS NULL;
$$;

CREATE FUNCTION host_capacity.release_certification(p_tenant uuid, p_device uuid, p_run uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_slot uuid;
BEGIN
    SELECT p.slot_id INTO STRICT v_slot FROM host_capacity.participant p
      WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
      FOR SHARE;
    PERFORM 1 FROM host_capacity.slot s WHERE s.id = v_slot FOR UPDATE;
    UPDATE host_capacity.reservation r SET released_at = clock_timestamp()
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant
        AND r.device_id = p_device AND r.lease_id = p_run AND r.work_kind = 'certification'
        AND r.slot_id = v_slot AND r.released_at IS NULL;
    RETURN FOUND;
END;
$$;

REVOKE ALL ON FUNCTION host_capacity.reserve_certification(uuid, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION host_capacity.owns_certification(uuid, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION host_capacity.pending_certification(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION host_capacity.release_certification(uuid, uuid, uuid) FROM PUBLIC;
COMMIT;
