import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from hypermesh_service import lab_controller as lab


@pytest.mark.parametrize("alias", ["macmini-1", "halo395-1", "halo495-1", "agx64-1", "j4012-1"])
def test_first_start_before_admission_and_replay(alias):
    row = SimpleNamespace(id=uuid4(), tenant_id=UUID(lab.TENANT), host_name=alias, enrolled=True,
                          lab=False, last_heartbeat_at=None, leaser_selling_hold=False,
                          admin_selling_hold=False, reboot_required=False,
                          path_b_state="uncertified", sell_state="n/a")
    body = lab.MaintenanceRequest(alias=alias, device_id=row.id, issued=int(time.time()),
                                  operation=uuid4(), action="first-start", signature="")
    session = Mock()
    session.scalar.return_value = None
    capacity = Mock(devices={(row.tenant_id, row.id)})

    def reserve(action, result, expected):
        capacity.maintenance.return_value = result
        request = body.model_copy(update={"action": action})
        response = lab.reserve_maintenance(session, row, request, capacity)
        capacity.maintenance.assert_called_with(row.tenant_id, row.id, body.operation, expected)
        return response

    assert b"/first-start/" in body.message()
    assert reserve("acquire", "occupied", "busy") == ("occupied", False)
    assert reserve("first-start", "occupied", "acquire") == ("occupied", False)
    assert reserve("first-start", "held", "acquire") == ("held", True)
    for field, value in (("admin_selling_hold", True), ("enrolled", False), ("sell_state", "paused"),
                         ("reboot_required", True), ("host_name", "other"), ("leaser_selling_hold", True)):
        old = getattr(row, field)
        setattr(row, field, value)
        assert reserve("first-start", "held", "busy") == ("held", False)
        setattr(row, field, old)
    session.scalar.return_value = uuid4()
    assert reserve("first-start", "held", "busy") == ("held", False)
    session.scalar.return_value = None
    row.last_heartbeat_at = time.time()
    row.lab = True
    assert reserve("first-start", "held", "busy") == ("held", False)
    if alias in ("agx64-1", "j4012-1"):
        assert reserve("acquire", "occupied", "busy") == ("occupied", False)
    assert reserve("release", "released", "release") == ("released", False)
