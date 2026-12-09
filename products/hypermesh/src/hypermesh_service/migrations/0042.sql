ALTER TABLE hypermesh_leases
    ADD COLUMN gateway_run_state varchar(16) NOT NULL DEFAULT 'running',
    ADD CONSTRAINT ck_hypermesh_lease_gateway_run_state
        CHECK (gateway_run_state IN ('running', 'paused', 'draining', 'cancelled'));
