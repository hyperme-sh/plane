ALTER TABLE hypermesh_devices ADD COLUMN IF NOT EXISTS reboot_required boolean NOT NULL DEFAULT false;
