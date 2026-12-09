from unittest.mock import Mock
from uuid import uuid4

import pytest

from hypermesh_service import shared_capacity


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [None, False, True])
async def test_reconcile_only_releases_durably_completed_bound_runs(monkeypatch, supported):
    tenant, device, unbound, completed, unfinished, foreign = (uuid4() for _ in range(6))
    authority = shared_capacity.SharedCapacity({(tenant, device)}, None)
    read = Mock(side_effect=[
        [(supported,)], [(device, completed), (device, unfinished), (unbound, foreign)], [(True,)],
    ])
    monkeypatch.setattr(authority, "_read", read)
    proof = Mock(side_effect=lambda store, tid, host, run: run == completed)
    monkeypatch.setattr(shared_capacity, "_certification_completed", proof)
    store = object()

    await authority.reconcile_certifications(store, tenant)

    if supported:
        assert [call.args[-1] for call in proof.call_args_list] == [completed, unfinished]
        assert read.call_count == 3
        assert read.call_args.args == (
            'SELECT host_capacity.release_certification(:tenant, :device, :run)',
        )
        assert read.call_args.kwargs == {"tenant": tenant, "device": device, "run": completed}
    else:
        proof.assert_not_called()
        assert read.call_count == 1
