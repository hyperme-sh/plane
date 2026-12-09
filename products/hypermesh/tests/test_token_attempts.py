from uuid import uuid4

from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.token_attempts import FinalUsage, TokenReservation, accounting


def test_final_receipt_is_immutable_and_execution_is_unique():
    store = MemoryPersistSession()
    tenant, lease, attempt, second = (uuid4() for _ in range(4))
    store.rows.setdefault("leases", {}).setdefault(str(tenant), {})[str(lease)] = {"status": "active"}
    hold = TokenReservation(task="t", step="s", model="m", recipe="a"*64,
                            input_source="tokenizer", input_tokens=2, output_tokens=3).model_dump()
    receipt = FinalUsage(execution_id="host-req", model="m", recipe="a"*64,
                         input_tokens=3, output_tokens=4).model_dump()

    def put(attempt_id, doc, final=False):
        return store.record_token_attempt(tenant, lease, attempt_id, doc, final=final)

    assert put(attempt, receipt, True) is None
    assert accounting(put(attempt, hold))["state"] == "reserved"
    assert put(attempt, hold | {"input_tokens": 1}) is None
    assert put(attempt, receipt | {"model": "other"}, True) is None
    assert store.record_token_attempt(uuid4(), lease, attempt, receipt, final=True) is None
    assert put(second, hold)
    store.rows["leases"][str(tenant)][str(lease)]["status"] = "closed"
    assert put(uuid4(), hold) is None
    for _ in range(2):
        assert accounting(put(attempt, receipt, True)) == {"state": "final", "reserved": hold, "actual": receipt}
    assert put(attempt, receipt | {"output_tokens": 0}, True) is None
    assert put(second, receipt, True) is None


def test_revision_binding_and_subcounts_preserve_totals():
    store = MemoryPersistSession()
    tenant, lease, attempt = (uuid4() for _ in range(3))
    store.rows.setdefault("leases", {}).setdefault(str(tenant), {})[str(lease)] = {"status": "active"}
    hold = TokenReservation(task="t", step="s", model="m", model_revision="sha256:original",
                            recipe="a"*64, input_source="tokenizer", input_tokens=8, output_tokens=12).model_dump(exclude_none=True)
    final = FinalUsage(execution_id="execution", model="m", model_revision="sha256:original",
                       recipe="a"*64, input_tokens=10, output_tokens=14,
                       cached_input_tokens=4, reasoning_tokens=6).model_dump(exclude_none=True)
    assert store.record_token_attempt(tenant, lease, attempt, hold, final=False)
    assert store.record_token_attempt(tenant, lease, attempt, final | {"model_revision": "different"}, final=True) is None
    missing = {k: v for k, v in final.items() if k != "model_revision"}
    assert store.record_token_attempt(tenant, lease, attempt, missing, final=True) is None
    for _ in range(2):
        row = store.record_token_attempt(tenant, lease, attempt, final, final=True)
        assert accounting(row)["actual"] == final
    assert final["input_tokens"] + final["output_tokens"] == 24
    assert store.record_token_attempt(tenant, lease, attempt, final | {"reasoning_tokens": 5}, final=True) is None


def test_optional_usage_fields_keep_legacy_shape_and_reject_invalid_subcounts():
    import pytest
    from pydantic import ValidationError

    base = dict(execution_id="execution", model="m", recipe="a"*64, input_tokens=3, output_tokens=4)
    assert FinalUsage(**base).model_dump(exclude_none=True) == base
    for extra in ({"cached_input_tokens": 4}, {"reasoning_tokens": 5}, {"reasoning_tokens": -1},
                  {"cached_input_tokens": True}):
        with pytest.raises(ValidationError):
            FinalUsage(**base, **extra)
