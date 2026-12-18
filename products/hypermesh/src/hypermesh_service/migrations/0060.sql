CREATE TABLE payment_budget_operations (
    tenant_id uuid NOT NULL,
    budget_id uuid NOT NULL REFERENCES crypto_agent_budgets(id),
    operation_id uuid NOT NULL,
    delta bigint NOT NULL CHECK (delta > 0),
    allocated_after bigint NOT NULL CHECK (allocated_after >= delta),
    ceiling bigint NOT NULL CHECK (ceiling >= allocated_after),
    PRIMARY KEY (tenant_id, budget_id, operation_id)
);
ALTER TABLE payment_budget_operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_budget_operations FORCE ROW LEVEL SECURITY;
CREATE POLICY budget_operation_tenant ON payment_budget_operations
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
