ALTER TABLE hypermesh_leases ADD COLUMN creation_intent jsonb;
ALTER TABLE hypermesh_leases ADD COLUMN refund_pending jsonb;
ALTER TABLE hypermesh_leases ADD COLUMN payment_currency varchar(8);
