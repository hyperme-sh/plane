-- Keep verified owner closure pending until its host is drained and de-enrolled.
ALTER TABLE hypermesh_devices ADD COLUMN owner_close_requested_at timestamptz;

CREATE INDEX ix_hm_devices_pending_owner_close
    ON hypermesh_devices (tenant_id, owner_close_requested_at)
    WHERE owner_close_requested_at IS NOT NULL;
