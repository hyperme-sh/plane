import pytest

from hypermesh_service.certification_shape import CertificationShape


def test_same_configuration_is_independent_of_inventory_order_and_case():
    first = CertificationShape(cpu=" Ryzen   AI ", gpus=["GPU B", "GPU A"], memory_bytes=64 << 30)
    second = CertificationShape(cpu="ryzen ai", gpus=["gpu a", "gpu b"], memory_bytes=64 << 30)
    assert first.signature == second.signature
    assert first.name == second.name


@pytest.mark.parametrize("delta", [
    {"cpu": "different CPU"},
    {"gpus": ["gpu a"]},
    {"gpus": ["gpu a", "gpu a"]},
    {"memory_bytes": 128 << 30},
])
def test_hardware_variants_have_separate_shape_identities(delta):
    original = {"cpu": "CPU", "gpus": ["gpu a", "gpu b"], "memory_bytes": 64 << 30}
    first = CertificationShape(**original)
    second = CertificationShape(**{**original, **delta})
    assert first.signature != second.signature
    assert first.name != second.name


@pytest.mark.asyncio
@pytest.mark.parametrize("approved,first_reference,expected", [
    (True, False, True),
    (False, False, False),
    (False, True, True),
])
async def test_native_workload_binds_shape_and_requires_approval_only_for_certification(
        approved, first_reference, expected):
    import uuid
    from types import SimpleNamespace

    from fastapi import HTTPException

    from hypermesh_service.native_certification import bind_native_shape

    tenant = uuid.uuid4()
    signature = "sha256:" + "a" * 64

    class Session:
        async def scalar(self, query, parameters):
            assert parameters == {"tenant": tenant, "signature": signature}
            return approved

    manifest = {}
    device = SimpleNamespace(hardware_shape_signature=signature)
    if expected:
        await bind_native_shape(Session(), tenant, device, manifest, first_reference=first_reference)
        assert manifest["hardware_shape_signature"] == signature
    else:
        with pytest.raises(HTTPException) as error:
            await bind_native_shape(Session(), tenant, device, manifest, first_reference=first_reference)
        assert error.value.status_code == 409
        assert not manifest


def test_approved_shape_intake_keeps_registration_and_reconciles_drift():
    from pydantic import BaseModel

    from hypermesh_service.certification_shape import reconcile_shape_intake
    from hypermesh_service.domain.models import PathAAttest

    class Device(BaseModel):
        enrolled: bool = True
        archived_at: str | None = None
        hardware_shape_signature: str
        path_a: PathAAttest

    signature = "sha256:" + "a" * 64
    host = Device(hardware_shape_signature=signature, path_a=PathAAttest(
        sku="agx", vendor="nvidia", module="tegra", intake_result="pending",
        identity="existing-registration",
    ))
    bronze = reconcile_shape_intake(host, False)
    assert bronze.path_a.intake_result == "accepted"
    assert bronze.path_a.approved_shape_signature is None
    assert bronze.path_a.identity == host.path_a.identity
    accepted = reconcile_shape_intake(host, True)
    assert accepted.path_a.intake_result == "accepted"
    assert accepted.path_a.identity == host.path_a.identity
    assert accepted.path_a.approved_shape_signature == signature
    assert reconcile_shape_intake(accepted, None) is accepted
    changed = accepted.model_copy(update={"hardware_shape_signature": "sha256:" + "b" * 64})
    assert reconcile_shape_intake(changed, False).path_a.intake_result == "accepted"
    assert reconcile_shape_intake(changed, True).path_a.approved_shape_signature == changed.hardware_shape_signature

@pytest.mark.parametrize("tier,tenant_match,shape_match,expected", [
    ("test", True, True, True),
    ("test", False, True, False),
    ("test", True, False, False),
    ("prod", True, True, False),
])
@pytest.mark.asyncio
async def test_heartbeat_applies_only_declared_test_shape(
        monkeypatch, tier, tenant_match, shape_match, expected):
    import json
    import uuid
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from hypermesh_service import certification_shape_registry as registry

    tenant = uuid.uuid4()
    shape = CertificationShape(cpu="tegra", gpus=["tegra"], memory_bytes=16 << 30)
    approvals = {str(tenant if tenant_match else uuid.uuid4()): [
        shape.signature if shape_match else "sha256:" + "0" * 64,
    ]}
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    monkeypatch.setenv("HYPERMESH_TEST_APPROVED_SHAPES", json.dumps(approvals))
    session = AsyncMock()

    @asynccontextmanager
    async def transaction(bound_tenant):
        assert bound_tenant == tenant
        yield session

    monkeypatch.setattr(registry.cert, "transaction", transaction)
    assert await registry.observe(tenant, shape) == shape.signature
    params = session.execute.await_args.args[1]
    assert params["signature"] == shape.signature
    assert params["declared"] is expected
