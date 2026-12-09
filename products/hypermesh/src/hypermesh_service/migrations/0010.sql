-- Preserve verified billing organization; unknown ownership stays NULL.
ALTER TABLE hypermesh_leases ADD COLUMN renter_organization_id uuid;
