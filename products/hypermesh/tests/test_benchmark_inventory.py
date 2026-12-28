"""The TEST fleet snapshot checks persisted plans without scheduling any work."""
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from fastapi import HTTPException
import pytest

from hypermesh_service import benchmark_inventory as inventory


@pytest.mark.parametrize("state", [
    "current", "missing_revision", "revision_mismatch", "missing_plan",
    "multiple_plans", "cancelled", "plan_mismatch",
])
def test_snapshot_before_first_host(state):
    session = MagicMock()
    revision = uuid4()
    item = dict(revision_id=str(revision), model_id="fixture", automatic_bundle="pack-v1")
    session.scalar.return_value = SimpleNamespace(
        class_id="agx-large", benchmark_revision=None if state == "missing_revision" else revision)
    session.get.return_value = SimpleNamespace(
        id=revision, tenant_id=UUID(inventory.TENANT), network="hyperme.sh", owner_id=None,
        kind="model", terms={} if state == "revision_mismatch" else item, cancelled_at=None)
    plan = SimpleNamespace(
        terms=dict(automatic_class="agx-large",
                   action=dict(kind="benchmark", bundle="thin-v1" if state == "plan_mismatch" else "pack-v1")),
        cancelled_at=1 if state == "cancelled" else None)
    count = {"multiple_plans": 2, "missing_plan": 0}.get(state, 1)
    session.scalars.return_value.all.return_value = [plan] * count
    assert inventory.plan_state(session, item, "agx-large") == state
    if state != "missing_revision":
        session.get.assert_called_once_with(inventory.FleetPlan, (UUID(inventory.TENANT), "hyperme.sh", revision))
    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_report_separates_classes_and_omits_fixture_data(monkeypatch):
    monkeypatch.setattr(inventory, "aliases", lambda: ("agx64-1", "j4012-1"))
    monkeypatch.setattr(inventory, "reviewed_inputs", lambda: [dict(classes=["nx-volume"], private="private")])
    monkeypatch.setattr(inventory, "plan_state", lambda *_: "current")
    result = inventory.benchmark_inventory(None)
    assert result["agx-large"] == "missing_review"
    assert result["nx-volume"] == "current"
    assert result["apple-silicon"] == "undeclared"
    assert len(result) == 5 and "private" not in str(result)

    def invalid():
        raise HTTPException(409, "private")

    monkeypatch.setattr(inventory, "reviewed_inputs", invalid)
    assert set(inventory.benchmark_inventory(None).values()) == {"invalid_review", "undeclared"}
