-- Expand organization quota bindings without retargeting historical actor rows.
ALTER TABLE hypermesh_leases DROP CONSTRAINT accounting_binding_complete;
ALTER TABLE hypermesh_leases ADD CONSTRAINT accounting_binding_complete CHECK (
 (accounting_ref IS NULL AND accounting_quantity IS NULL AND accounting_expires_at IS NULL AND accounting_backend IS NULL)
 OR (accounting_quantity IS NOT NULL AND accounting_backend IN ('internal','none','http','org:internal','org:none','org:http')
     AND billing_record_id IS NULL AND ((accounting_ref IS NULL AND accounting_expires_at IS NULL)
       OR (accounting_ref IS NOT NULL AND accounting_expires_at IS NOT NULL))
     AND (left(accounting_backend,4) <> 'org:' OR renter_organization_id IS NOT NULL)));
CREATE FUNCTION plane_organization_accounting_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (TG_OP <> 'INSERT' AND left(OLD.accounting_backend,4) = 'org:')
    OR (TG_OP <> 'DELETE' AND left(NEW.accounting_backend,4) = 'org:') THEN
  IF current_setting('app.plane_organization_accounting_writer',true) IS DISTINCT FROM '1' THEN
   RAISE EXCEPTION 'Organization allocation requires a compatible Plane writer' USING ERRCODE='42501';
  END IF;
 END IF;
 IF TG_OP='UPDATE' AND OLD.accounting_backend IS NOT NULL AND
    (NEW.accounting_backend IS DISTINCT FROM OLD.accounting_backend OR
     NEW.renter_organization_id IS DISTINCT FROM OLD.renter_organization_id OR
     NEW.renter_user_id IS DISTINCT FROM OLD.renter_user_id OR
     NEW.tenant_id IS DISTINCT FROM OLD.tenant_id) THEN
  RAISE EXCEPTION 'Original quota scope is immutable' USING ERRCODE='42501';
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER plane_organization_accounting_guard BEFORE INSERT OR UPDATE OR DELETE ON hypermesh_leases
 FOR EACH ROW EXECUTE FUNCTION plane_organization_accounting_guard();
