ALTER TABLE hypermesh_accounting_grant_audit
    DROP CONSTRAINT hypermesh_accounting_grant_audit_unit_check,
    ADD CONSTRAINT hypermesh_accounting_grant_audit_unit_check
        CHECK (unit IN ('milliseconds', 'tokens'));
