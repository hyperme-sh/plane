ALTER TABLE hypermesh_catalog ADD COLUMN IF NOT EXISTS benchmark_revision uuid;
ALTER TABLE hypermesh_catalog ADD COLUMN IF NOT EXISTS benchmark_envelope jsonb;
