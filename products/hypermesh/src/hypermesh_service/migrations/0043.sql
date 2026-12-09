-- Owner cleanup. Apply after every Plane replica has stopped mapping this field.
ALTER TABLE hypermesh_leases DROP COLUMN IF EXISTS checkout_session_id;
