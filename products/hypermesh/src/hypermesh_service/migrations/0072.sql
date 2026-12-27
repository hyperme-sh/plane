-- The replacement enrollment reuses the owner's name or serial.
UPDATE hypermesh_devices AS old
SET sell_state = 'off'
WHERE NOT old.enrolled AND old.archived_at IS NOT NULL
  AND old.sell_state = 'paused' AND old.owner_close_requested_at IS NULL
  AND EXISTS (
    SELECT 1 FROM hypermesh_devices AS successor
    WHERE successor.tenant_id = old.tenant_id
      AND successor.host_org_id = old.host_org_id
      AND successor.id <> old.id AND successor.created_at >= old.archived_at
      AND (successor.serial = old.serial OR successor.host_name = old.host_name)
  );
