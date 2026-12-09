-- Expand only: legacy paid rows and billing identifiers remain readable.
ALTER TABLE hypermesh_leases ADD COLUMN accounting_ref varchar(128);
ALTER TABLE hypermesh_leases ADD COLUMN accounting_quantity jsonb;
ALTER TABLE hypermesh_leases ADD COLUMN accounting_expires_at bigint;
ALTER TABLE hypermesh_leases ADD COLUMN accounting_backend varchar(16);
ALTER TABLE hypermesh_leases ADD CONSTRAINT accounting_binding_complete CHECK (
 (accounting_ref IS NULL AND accounting_quantity IS NULL AND accounting_expires_at IS NULL AND accounting_backend IS NULL)
 OR (accounting_quantity IS NOT NULL AND accounting_backend IN ('internal','none','http')
     AND billing_record_id IS NULL AND ((accounting_ref IS NULL AND accounting_expires_at IS NULL)
       OR (accounting_ref IS NOT NULL AND accounting_expires_at IS NOT NULL))));
CREATE TABLE accounting_scope_state (
 tenant_id text NOT NULL, subject_id text NOT NULL, state jsonb NOT NULL,
 PRIMARY KEY(tenant_id,subject_id)
);

ALTER TABLE hypermesh_leases ADD COLUMN accounting_reconciliation jsonb;

-- Install the writer boundary before admitting neutral allocations. Old readers
-- and legacy writes remain compatible, but old settlement cannot erase debt.
CREATE FUNCTION plane_accounting_writer_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (TG_OP <> 'INSERT' AND OLD.accounting_backend IS NOT NULL)
    OR (TG_OP <> 'DELETE' AND NEW.accounting_backend IS NOT NULL) THEN
  IF current_setting('app.plane_accounting_writer',true) IS DISTINCT FROM '1' THEN
   RAISE EXCEPTION 'Neutral allocation requires an accounting-compatible Plane writer' USING ERRCODE='42501';
  END IF;
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER plane_accounting_writer_guard BEFORE INSERT OR UPDATE OR DELETE ON hypermesh_leases
 FOR EACH ROW EXECUTE FUNCTION plane_accounting_writer_guard();
