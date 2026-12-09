ALTER TABLE hypermesh_devices
    ADD COLUMN leaser_selling_hold boolean NOT NULL DEFAULT false,
    ADD COLUMN admin_selling_hold boolean NOT NULL DEFAULT false;
