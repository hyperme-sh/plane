"""Projection and outbox changes share one owner transaction."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace as NS
import ast
from pathlib import Path
import uuid
import pytest
from hypermesh_service import transactional_events as events
from hypermesh_service.persist import SqlPersistSession, dump_for_persist
from hypermesh_service.domain.models import Lease, Device, PathAAttest, CertJob

TENANT = uuid.UUID(int=101)
KEY = uuid.UUID(int=102)
NOW = datetime(2026, 11, 12, tzinfo=UTC)


def projection(kind):
    if kind.startswith("lease"):
        status = kind.split("_")[1]
        obj = Lease(
            id=KEY,
            tenant_id=TENANT,
            kind="p1_hardware",
            status=status,
            renter_user_id=uuid.UUID(int=103),
            class_id="agx-large",
            reserved_hours=1,
            created_at=NOW,
            activated_at=NOW,
            ended_at=NOW if status != "active" else None,
        )
        return "leases", dump_for_persist(obj)
    if kind.startswith("device"):
        enrolled = kind == "device_enrolled"
        obj = Device(
            id=KEY,
            tenant_id=TENANT,
            class_id="agx-large",
            host_org_id=uuid.UUID(int=104),
            serial="unit-device",
            path_a=PathAAttest(
                sku="unit", vendor="unit", module="unit", identity="unit"
            ),
            created_at=NOW,
            enrolled=enrolled,
            archived_at=None if enrolled else NOW,
            enroll_token_used_hash="a" * 64,
            device_secret_hash="b" * 64,
        )
        return "devices", dump_for_persist(obj)
    obj = CertJob(
        id=KEY,
        tenant_id=TENANT,
        device_id=uuid.UUID(int=105),
        created_at=NOW,
        completed_at=NOW,
        kind="instance_check" if kind == "instance_failed" else "path_b",
        suite_id="unit",
        status="passed" if kind == "cert_passed" else "failed",
    )
    return "jobs", dump_for_persist(obj)


class Session:
    def __init__(self, outcome):
        self.outcome = outcome
        self.committed = {"state": {}, "events": {}}
        self.lock_timeout_set = False
        self.staged = deepcopy(self.committed)

    def __enter__(self):
        self.lock_timeout_set = False
        return self

    def __exit__(self, *args):
        self.rollback()

    def merge(self, row):
        assert self.lock_timeout_set
        self.staged["state"][row.id] = row
        return row

    def flush(self):
        pass

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql == "SET LOCAL lock_timeout = '500ms'":
            self.lock_timeout_set = True
            return None
        if "set_config" in sql or "pg_advisory_xact_lock" in sql:
            return None
        if sql.startswith("SELECT id FROM service_outbox"):
            return NS(
                scalar=lambda: (
                    params["id"] if params["id"] in self.staged["events"] else None
                )
            )
        if "SELECT id FROM hypermesh_leases" in sql:
            return NS(first=lambda: None)
        assert "INSERT INTO service_outbox" in sql
        if self.outcome == "insert_failure":
            raise RuntimeError("outbox refused")
        self.staged["events"][params["id"]] = params["envelope"]

    def commit(self):
        if self.outcome == "rollback":
            raise RuntimeError("commit refused")
        self.committed = deepcopy(self.staged)

    def rollback(self):
        self.lock_timeout_set = False
        self.staged = deepcopy(self.committed)


@pytest.mark.parametrize(
    "kind",
    [
        "lease_active",
        "lease_ended",
        "lease_failed",
        "device_enrolled",
        "device_deenrolled",
        "cert_passed",
        "cert_failed",
        "instance_failed",
    ],
)
@pytest.mark.parametrize("outcome", ["commit", "retry", "rollback", "insert_failure"])
def test_projection_atomicity(kind, outcome, monkeypatch):
    from hypermesh_service import lease_outcomes

    # Existing accounting events have separate tests; exercise the migrated writer.
    monkeypatch.setattr(lease_outcomes, "enqueue_lease_outcome", lambda *a: None)
    table, payload = projection(kind)
    session = Session(outcome)
    persistence = SqlPersistSession(lambda: session)

    def write():
        with events.transition(table, KEY):
            persistence.upsert(table, TENANT, KEY, payload)

    if outcome in ("rollback", "insert_failure"):
        with pytest.raises(RuntimeError):
            write()
    else:
        write()
        if outcome == "retry":
            write()
    count = int(outcome in ("commit", "retry"))
    assert len(session.committed["state"]) == len(session.committed["events"]) == count
    if count:
        envelope = next(iter(session.committed["events"].values()))
        assert envelope["tenant_id"] == str(TENANT)
        assert "device_secret_hash" not in str(envelope)


def test_no_unbound_or_shared_log_writer():
    import re

    for path in Path(events.__file__).parent.rglob("*.py"):
        source = path.read_text()
        assert "get_tenant_event_publisher" not in source, path
        assert "PostgresEventPublisher" not in source, path
        assert "ServiceBusTenantEventPublisher" not in source, path
        assert not re.search(
            r"(?i)\b(?:insert\s+into|update|delete\s+from)\s+controlplane_events\b",
            source,
        ), path
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr != "publish", path
