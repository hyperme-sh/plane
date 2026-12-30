-- Same physical slot and unique live-reservation index as leases and certification.
BEGIN;
ALTER TABLE host_capacity.reservation DROP CONSTRAINT reservation_work_kind_check;
ALTER TABLE host_capacity.reservation ADD CONSTRAINT reservation_work_kind_check
    CHECK (work_kind IN ('lease', 'certification', 'maintenance'));

CREATE FUNCTION host_capacity.maintenance(p_tenant uuid, p_device uuid, p_operation uuid, p_action text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    slot uuid;
    previous host_capacity.reservation%ROWTYPE;
BEGIN
    SELECT p.slot_id INTO STRICT slot FROM host_capacity.participant p
      WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
      FOR SHARE;
    PERFORM 1 FROM host_capacity.slot s WHERE s.id = slot FOR UPDATE;
    IF p_action = 'status' THEN
        IF EXISTS (SELECT 1 FROM host_capacity.reservation r WHERE r.slot_id = slot
                   AND r.work_kind = 'maintenance' AND r.released_at IS NULL) THEN
            RETURN 'held';
        END IF;
        RETURN 'idle';
    END IF;
    SELECT * INTO previous FROM host_capacity.reservation r
      WHERE r.login_role = session_user AND r.tenant_id = p_tenant AND r.device_id = p_device
        AND r.work_kind = 'maintenance' AND r.lease_id = p_operation AND r.slot_id = slot;
    IF FOUND THEN
        IF previous.released_at IS NOT NULL THEN RETURN 'released'; END IF;
        IF p_action = 'release' THEN
            UPDATE host_capacity.reservation r SET released_at = clock_timestamp()
              WHERE r.slot_id = slot AND r.released_at IS NULL AND r.work_kind = 'maintenance'
                AND r.lease_id = p_operation;
            RETURN 'released';
        END IF;
        IF p_action = 'acquire' THEN RETURN 'held'; END IF;
    ELSIF p_action = 'acquire' THEN
        INSERT INTO host_capacity.reservation(slot_id, login_role, tenant_id, device_id, lease_id, work_kind)
          VALUES (slot, session_user, p_tenant, p_device, p_operation, 'maintenance')
          ON CONFLICT (slot_id) WHERE released_at IS NULL DO NOTHING;
        IF FOUND THEN RETURN 'held'; END IF;
        RETURN 'occupied';
    END IF;
    RETURN 'unknown';
END;
$$;
REVOKE ALL ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text) TO plane_capacity_test;
COMMIT;
