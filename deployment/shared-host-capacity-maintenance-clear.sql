-- Only the calling TEST participant can observe its own physical slot.
BEGIN;
CREATE FUNCTION host_capacity.maintenance_clear(p_tenant uuid, p_device uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM host_capacity.participant p
        WHERE p.login_role = session_user AND p.tenant_id = p_tenant AND p.device_id = p_device
          AND NOT EXISTS (
              SELECT 1 FROM host_capacity.reservation r
              WHERE r.slot_id = p.slot_id AND r.released_at IS NULL AND r.work_kind = 'maintenance'
          )
    )
$$;
REVOKE ALL ON FUNCTION host_capacity.maintenance_clear(uuid,uuid) FROM PUBLIC, plane_capacity_production;
GRANT EXECUTE ON FUNCTION host_capacity.maintenance_clear(uuid,uuid) TO plane_capacity_test;
COMMIT;
