"""Flagged-request records from automated safety screening."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from hypermesh_service.domain.models import IssuedTicket, Lease
from hypermesh_service.safety_flags import (
    CSAM_RETENTION,
    NON_CSAM_RETENTION,
    delete_after,
    MemorySafetyFlagStore,
    SafetyFlagIn,
    sweep_expired_flags,
)
from hypermesh_service.seed import MARKETPLACE_TENANT_ID

from conftest import internal_settle_headers, tenant_session_headers

FLAGGED = "I want to kill myself tonight, nothing helps."


@pytest.fixture
def payment_client():
    # Safety contracts do not use billing. Keep the public-core suite runnable
    # without importing the optional private payment implementation.
    from hypermesh_service.payment_client import UnavailablePaymentClient
    return UnavailablePaymentClient()


LEASE_ID = uuid.UUID(int=201)
SECOND_LEASE_ID = uuid.UUID(int=202)
RENTER_ID = uuid.UUID(int=203)


async def _gateway_headers(http_client, app, *, assign_leases=True) -> dict[str, str]:
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "safety-reporting-gateway" if assign_leases else "other-gateway"},
    )
    assert issued.status_code == 201, issued.text
    if assign_leases:
        gateway_id = uuid.UUID(issued.json()["id"])
        store = app.state.hm_store
        now = datetime.now(UTC)
        for lease_id in (LEASE_ID, SECOND_LEASE_ID):
            device_id = uuid.uuid4()
            store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = Lease(
                id=lease_id, tenant_id=MARKETPLACE_TENANT_ID, renter_user_id=RENTER_ID,
                device_id=device_id, kind="p1_hardware", status="active", class_id="fixture",
                reserved_hours=1, created_at=now,
            )
            store.tickets_for(MARKETPLACE_TENANT_ID)[lease_id] = IssuedTicket(
                lease_id=lease_id, device_id=device_id, assigned_gateway_id=gateway_id,
                client_address="192.0.2.1", exp=now + timedelta(hours=1), ticket="fixture-ticket",
            )
    return {
        "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
        "Authorization": f"Bearer {issued.json()['service_secret']}",
    }


def _body(**overrides) -> dict:
    body = {
        "id": str(uuid.uuid4()),
        "lease_id": str(LEASE_ID),
        "subject": "pk_test",
        "door": "chat",
        "category": "self_harm",
        "action": "allow",
        "rule_id": "self_harm.intent",
        "classifier_version": "safety-rules-v1",
        "flagged_text": FLAGGED,
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    body.update(overrides)
    return body


def _reviewer() -> dict[str, str]:
    return tenant_session_headers(
        MARKETPLACE_TENANT_ID,
        sub="reviewer-sub",
        extra_roles=["admin"],
        permissions=["operator:console", "operator:resolve"],
    )


@pytest.mark.asyncio
async def test_gateway_records_once_and_operator_reviews(http_client, tenant_headers, app, caplog):
    caplog.set_level(logging.DEBUG)
    gateway = await _gateway_headers(http_client, app)
    body = _body()
    first = await http_client.post("/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=body)
    again = await http_client.post("/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=body)
    assert first.status_code == 201, first.text
    assert again.status_code == 201
    store = app.state.safety_flag_store
    rows = store.list(MARKETPLACE_TENANT_ID, state="all", limit=10)
    assert len(rows) == 1
    assert rows[0]["classifier_version"] == "safety-rules-v1"
    assert rows[0]["subject"] == str(RENTER_ID)

    listed = await http_client.get("/api/v1/hypermesh/safety-flags", headers=_reviewer())
    assert listed.status_code == 200, listed.text
    flags = listed.json()["flags"]
    assert [flag["id"] for flag in flags] == [body["id"]]
    assert "flagged_text" not in flags[0]
    assert FLAGGED not in listed.text

    one = await http_client.get(f"/api/v1/hypermesh/safety-flags/{body['id']}", headers=_reviewer())
    assert one.status_code == 200
    assert one.json()["flagged_text"] == FLAGGED
    assert one.json()["category"] == "self_harm"

    closed = await http_client.post(
        f"/api/v1/hypermesh/safety-flags/{body['id']}/close",
        headers=_reviewer(),
        json={"outcome": "no_action"},
    )
    assert closed.status_code == 200, closed.text
    view = closed.json()
    assert view["review_outcome"] == "no_action"
    assert view["reviewed_by"] == "renter@example.com"
    closed_at = datetime.fromisoformat(view["review_closed_at"])
    assert datetime.fromisoformat(view["delete_after"]) == closed_at
    twice = await http_client.post(
        f"/api/v1/hypermesh/safety-flags/{body['id']}/close",
        headers=_reviewer(),
        json={"outcome": "actioned"},
    )
    assert twice.status_code == 404
    assert store.get(MARKETPLACE_TENANT_ID, uuid.UUID(body["id"])) is None
    open_now = await http_client.get("/api/v1/hypermesh/safety-flags", headers=_reviewer())
    assert open_now.json()["flags"] == []
    missing = await http_client.get(f"/api/v1/hypermesh/safety-flags/{uuid.uuid4()}", headers=_reviewer())
    assert missing.status_code == 404
    assert FLAGGED not in caplog.text


@pytest.mark.asyncio
async def test_gateway_cannot_record_flags_for_unknown_or_unassigned_leases(http_client, app):
    assigned = await _gateway_headers(http_client, app)
    unassigned = await _gateway_headers(http_client, app, assign_leases=False)
    path = "/api/v1/hypermesh/gateway/safety-flags"
    assert (await http_client.post(path, headers=assigned, json=_body(lease_id=str(uuid.uuid4())))).status_code == 404
    assert (await http_client.post(path, headers=unassigned, json=_body())).status_code == 404
    assert app.state.safety_flag_store.list(MARKETPLACE_TENANT_ID, state="all", limit=10) == []


@pytest.mark.asyncio
async def test_ingest_needs_the_gateway_credential(http_client, tenant_headers):
    refused = await http_client.post(
        "/api/v1/hypermesh/gateway/safety-flags", headers=tenant_headers, json=_body()
    )
    assert refused.status_code == 401
    bad = await http_client.post(
        "/api/v1/hypermesh/gateway/safety-flags",
        headers={"X-Tenant-ID": str(MARKETPLACE_TENANT_ID), "Authorization": "Bearer hm_gw_nope"},
        json=_body(),
    )
    assert bad.status_code == 401


@pytest.mark.asyncio
async def test_ingest_rejects_unknown_category_and_oversized_text(http_client, app):
    gateway = await _gateway_headers(http_client, app)
    unknown = await http_client.post(
        "/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=_body(category="spam")
    )
    assert unknown.status_code == 422
    huge = await http_client.post(
        "/api/v1/hypermesh/gateway/safety-flags",
        headers=gateway,
        json=_body(flagged_text="x" * 16_385),
    )
    assert huge.status_code == 422


@pytest.mark.asyncio
async def test_review_routes_are_operator_only(http_client, tenant_headers):
    from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt

    flag_id = uuid.uuid4()
    service_key = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="service",
    )
    support = tenant_session_headers(
        MARKETPLACE_TENANT_ID, extra_roles=["admin"], permissions=["operator:console", "operator:support"]
    )
    for headers, expected in (
        ({"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)}, 401),
        (tenant_headers, 403),
        (support, 403),
        ({"X-Tenant-ID": str(MARKETPLACE_TENANT_ID), "Authorization": f"Bearer {service_key}"}, 403),
    ):
        for method, path, kwargs in (
            ("GET", "/api/v1/hypermesh/safety-flags", {}),
            ("GET", f"/api/v1/hypermesh/safety-flags/{flag_id}", {}),
            ("POST", f"/api/v1/hypermesh/safety-flags/{flag_id}/close", {"json": {"outcome": "no_action"}}),
        ):
            response = await http_client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == expected, (headers.keys(), path, response.text)


def _row(created_at: datetime, *, closed_at: datetime | None = None) -> dict:
    body = SafetyFlagIn(**_body()).model_dump()
    return {
        **body,
        "tenant_id": MARKETPLACE_TENANT_ID,
        "gateway_id": uuid.uuid4(),
        "created_at": created_at,
        "review_closed_at": closed_at,
        "reviewed_by": "reviewer" if closed_at else None,
        "review_outcome": "no_action" if closed_at else None,
    }


@pytest.mark.parametrize("category,period", [
    ("csam", CSAM_RETENTION), ("self_harm", NON_CSAM_RETENTION),
    ("malware_intrusion", NON_CSAM_RETENTION), ("violent_extremism", NON_CSAM_RETENTION),
])
def test_retention_boundary_and_review_cannot_extend(category, period):
    store = MemorySafetyFlagStore()
    now = datetime.now(UTC) + period
    for offset in (-1, 0, 1):
        created = now - period + timedelta(seconds=offset)
        row = {**_row(created), "occurred_at": created, "category": category}
        assert store.insert(row)
    assert sweep_expired_flags(store, now) == 2
    assert len(store.list(MARKETPLACE_TENANT_ID, state="all", limit=10)) == 1
    assert sweep_expired_flags(store, now) == 0
    created = now - timedelta(days=10)
    row = {**_row(created, closed_at=now), "occurred_at": created, "category": category}
    assert delete_after(row) == (created + period if category == "csam" else now)


@pytest.mark.parametrize("category", ["self_harm", "malware_intrusion", "violent_extremism"])
def test_non_csam_close_removes_text_and_metadata_immediately(category):
    store = MemorySafetyFlagStore()
    now = datetime.now(UTC)
    row = {**_row(now), "category": category}
    store.insert(row)
    other = {**_row(now), "tenant_id": uuid.uuid4()}
    store.insert(other)
    closed = store.close(row["tenant_id"], row["id"], reviewer="r", outcome="actioned", now=now)
    assert closed["review_outcome"] == "actioned"
    assert store.get(row["tenant_id"], row["id"]) is None
    assert store.get(other["tenant_id"], other["id"]) is not None


def test_csam_review_keeps_original_deadline():
    store = MemorySafetyFlagStore()
    now = datetime.now(UTC)
    created = now - timedelta(days=20)
    row = {**_row(created), "occurred_at": created, "category": "csam"}
    store.insert(row)
    closed = store.close(row["tenant_id"], row["id"], reviewer="r", outcome="actioned", now=now)
    assert delete_after(closed) == created + CSAM_RETENTION
    assert store.get(row["tenant_id"], row["id"]) is not None


def test_event_replay_and_future_timestamps_cannot_extend_deadline():
    now = datetime.now(UTC)
    for category, period in [("csam", CSAM_RETENTION), ("self_harm", NON_CSAM_RETENTION)]:
        row = {**_row(now), "category": category, "occurred_at": now - period}
        assert delete_after(row) == now
        row["occurred_at"] = now + timedelta(days=1000)
        assert delete_after(row) == now + period


def test_flag_body_repr_has_no_text():
    body = SafetyFlagIn(**_body())
    assert FLAGGED not in repr(body)
    assert FLAGGED not in str(body)


@pytest.mark.asyncio
async def test_ingest_store_failure_does_not_log_text(http_client, tenant_headers, app, caplog):
    caplog.set_level(logging.DEBUG)
    gateway = await _gateway_headers(http_client, app)

    class _Broken(MemorySafetyFlagStore):
        def insert(self, row):
            raise RuntimeError(f"INSERT failed [parameters: {row['flagged_text']}]")

    app.state.safety_flag_store = _Broken()
    response = await http_client.post(
        "/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=_body()
    )
    assert response.status_code == 503
    assert FLAGGED not in response.text
    assert FLAGGED not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_list_pages_with_a_cursor_while_records_close(http_client, app):
    gateway = await _gateway_headers(http_client, app)
    ids = set()
    for _ in range(5):
        body = _body()
        ids.add(body["id"])
        posted = await http_client.post(
            "/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=body
        )
        assert posted.status_code == 201
    seen: list[str] = []
    cursor = None
    while True:
        params = {"state": "open", "limit": 2}
        if cursor:
            params["before"] = cursor
        page = await http_client.get(
            "/api/v1/hypermesh/safety-flags", headers=_reviewer(), params=params
        )
        assert page.status_code == 200, page.text
        data = page.json()
        seen.extend(flag["id"] for flag in data["flags"])
        # Closing records already read does not shift the next page.
        for flag in data["flags"]:
            closed = await http_client.post(
                f"/api/v1/hypermesh/safety-flags/{flag['id']}/close",
                headers=_reviewer(),
                json={"outcome": "no_action"},
            )
            assert closed.status_code == 200, closed.text
        cursor = data["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen))
    assert ids <= set(seen)


@pytest.mark.asyncio
async def test_list_rejects_a_bad_cursor(http_client, tenant_headers):
    page = await http_client.get(
        "/api/v1/hypermesh/safety-flags", headers=_reviewer(), params={"before": "nope"}
    )
    assert page.status_code == 422


@pytest.mark.asyncio
async def test_daily_lease_cap_keeps_counting_without_text(
    http_client, tenant_headers, app, monkeypatch
):
    monkeypatch.setenv("HYPERMESH_SAFETY_FLAG_DAILY_CAP", "2")
    gateway = await _gateway_headers(http_client, app)
    bodies = [_body(lease_id=str(LEASE_ID), category="csam", action="block") for _ in range(4)]
    for body in bodies:
        posted = await http_client.post(
            "/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=body
        )
        assert posted.status_code == 201, posted.text
    other = _body(lease_id=str(SECOND_LEASE_ID))
    assert (
        await http_client.post(
            "/api/v1/hypermesh/gateway/safety-flags", headers=gateway, json=other
        )
    ).status_code == 201
    store = app.state.safety_flag_store
    rows = {row["id"]: row for row in store.list(MARKETPLACE_TENANT_ID, state="all", limit=50)}
    kept = [rows[uuid.UUID(b["id"])] for b in bodies]
    assert len(kept) == 4  # every flag is counted
    assert [row["text_withheld"] for row in kept] == [False, False, True, True]
    assert [bool(row["flagged_text"]) for row in kept] == [True, True, False, False]
    assert rows[uuid.UUID(other["id"])]["text_withheld"] is False
    view = await http_client.get(
        f"/api/v1/hypermesh/safety-flags/{bodies[3]['id']}", headers=_reviewer()
    )
    assert view.status_code == 200
    assert view.json()["text_withheld"] is True
    assert view.json()["flagged_text"] == ""


def test_memory_store_cap_count_stops_at_the_limit():
    store = MemorySafetyFlagStore()
    tenant, lease = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    since = now - timedelta(days=1)
    for _ in range(5):
        inserted, _ = store.insert_capped(
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant,
                "lease_id": lease,
                "flagged_text": "flagged",
                "category": "self_harm",
                "occurred_at": now,
                "created_at": now,
            },
            cap=2,
            since=since,
        )
        assert inserted
    assert store.count_since(tenant, lease, since) == 5
    assert store.count_since(tenant, lease, since, limit=2) == 2
    assert store.count_since(tenant, lease, since, limit=0) == 0


def test_invalid_database_text_is_rejected_before_ingest():
    import pytest
    from pydantic import ValidationError
    for field in ["subject", "rule_id", "classifier_version", "flagged_text"]:
        with pytest.raises(ValidationError):
            SafetyFlagIn(**_body(**{field: "poison\x00text"}))


@pytest.mark.asyncio
async def test_retry_after_review_close_cannot_restore_payload(http_client, tenant_headers, app):
    gateway = await _gateway_headers(http_client, app)
    body = _body(occurred_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat())
    path = "/api/v1/hypermesh/gateway/safety-flags"
    assert (await http_client.post(path, headers=gateway, json=body)).status_code == 201
    assert (await http_client.post(f"/api/v1/hypermesh/safety-flags/{body['id']}/close",
        headers=_reviewer(), json={"outcome": "no_action"})).status_code == 200
    assert (await http_client.post(path, headers=gateway, json=body)).status_code == 201
    assert app.state.safety_flag_store.get(MARKETPLACE_TENANT_ID, uuid.UUID(body["id"])) is None
    assert (await http_client.get(f"/api/v1/hypermesh/safety-flags/{body['id']}", headers=_reviewer())).status_code == 404


def test_expired_close_refuses_metadata_and_expired_retry_stays_deleted():
    store = MemorySafetyFlagStore()
    now = datetime.now(UTC)
    row = {**_row(now), "occurred_at": now}
    assert store.insert(row)
    expiry = now + NON_CSAM_RETENTION
    assert store.close(row["tenant_id"], row["id"], reviewer="r", outcome="actioned", now=expiry) is None
    assert store.sweep(expiry) == 1
    assert row["id"] not in store._retry_markers
    # A delayed retry retains its original event time, even if server creation
    # time is refreshed. Check with the same clock used by insertion.
    old = {**row, "created_at": now, "occurred_at": now - NON_CSAM_RETENTION}
    assert not store.insert(old)


def test_future_event_cannot_create_unbounded_retry_marker():
    store = MemorySafetyFlagStore()
    now = datetime.now(UTC)
    assert not store.insert({**_row(now), "occurred_at": now + timedelta(hours=1)})
    assert not store._retry_markers
