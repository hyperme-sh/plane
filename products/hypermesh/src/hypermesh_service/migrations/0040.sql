-- Existing tag assignments keep the authority's canonical hash and image.
-- Normalize only Plane-owned JSON. The catalog seed separately replaces its old default.
ALTER TABLE hypermesh_model_validations NO FORCE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_leases NO FORCE ROW LEVEL SECURITY;

UPDATE hypermesh_model_validations
SET target = (target - 'runtime_image_digest')
    || jsonb_build_object('runtime_image', target->'runtime_image_digest')
WHERE NOT (target ? 'runtime_image')
  AND target->>'runtime_image_digest' ~ '^[^@[:space:]]+/[^@[:space:]]+:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$';

UPDATE hypermesh_model_validations
SET evidence = (evidence - 'runtime_image_digest')
    || jsonb_build_object('runtime_image', evidence->'runtime_image_digest')
WHERE NOT (evidence ? 'runtime_image')
  AND evidence->>'runtime_image_digest' ~ '^[^@[:space:]]+/[^@[:space:]]+:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$';

UPDATE hypermesh_leases
SET private_model = jsonb_set(
    private_model, '{target}',
    ((private_model->'target') - 'runtime_image_digest')
    || jsonb_build_object('runtime_image', private_model #> '{target,runtime_image_digest}'))
WHERE NOT ((private_model->'target') ? 'runtime_image')
  AND private_model #>> '{target,runtime_image_digest}' ~ '^[^@[:space:]]+/[^@[:space:]]+:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$';

ALTER TABLE hypermesh_leases FORCE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_model_validations FORCE ROW LEVEL SECURITY;
