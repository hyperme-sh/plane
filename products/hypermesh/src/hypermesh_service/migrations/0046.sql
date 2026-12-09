-- Install the owner closure marker even when 0044 was never applied.
ALTER TABLE hypermesh_devices ADD COLUMN IF NOT EXISTS owner_close_requested_at timestamptz;

CREATE INDEX IF NOT EXISTS ix_hm_devices_pending_owner_close
    ON hypermesh_devices (tenant_id, owner_close_requested_at)
    WHERE owner_close_requested_at IS NOT NULL;
