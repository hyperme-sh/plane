-- A drained participant can disappear from the current inventory. Its UUID
-- still identifies the original owner and physical slot if it returns.
BEGIN;
LOCK TABLE host_capacity.participant IN ACCESS EXCLUSIVE MODE;
CREATE TABLE host_capacity.device_assignment (
    device_id uuid PRIMARY KEY,
    login_role name NOT NULL,
    tenant_id uuid NOT NULL,
    slot_id uuid NOT NULL REFERENCES host_capacity.slot
);
INSERT INTO host_capacity.device_assignment (device_id, login_role, tenant_id, slot_id)
SELECT device_id, login_role, tenant_id, slot_id FROM host_capacity.participant
UNION
SELECT device_id, login_role, tenant_id, slot_id FROM host_capacity.reservation;
COMMIT;
