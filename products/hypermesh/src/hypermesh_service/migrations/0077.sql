-- Keep synthetic fixture metadata out of ordinary device projections.
ALTER TABLE hypermesh_devices
    ADD COLUMN IF NOT EXISTS lab_fixture_terms jsonb,
    ADD COLUMN IF NOT EXISTS lab_controller_last_issue bigint;
