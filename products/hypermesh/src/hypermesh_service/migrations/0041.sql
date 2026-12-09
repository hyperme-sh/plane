-- The runtime column holds an image reference (repository:tag), not a digest.
-- A digest is provenance only and never selects what runs.
ALTER TABLE hypermesh_catalog RENAME COLUMN image_digest TO image_ref;
ALTER TABLE hypermesh_jobs RENAME COLUMN image_digest TO image_ref;
ALTER TABLE hypermesh_scorecards RENAME COLUMN image_digest TO image_ref;
