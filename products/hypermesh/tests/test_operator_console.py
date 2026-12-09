from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Console gate, claim split, and durable ban versus suspend."""


import uuid

import pytest
from api.domain.enum.permission import Permission
from api.domain.operator.bans import (
    HOST_IMAGE_ACTIONS,
    BanBook,
    NoUserSuspend,
    ban_book,
    host_action_allowed,
)
from api.domain.operator.claims import (
    console_allowed,
    human_may_resolve,
    program_may_edit_suite,
    resolve_actor_allowed,
    support_allowed,
)
from api.domain.operator.mail import (
    MailForwarder,
    MailQuota,
    prepare_password_reset,
)
from api.domain.operator.plugins import plugin_by_id, registry_has_payments
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service.operator_auth import OPERATOR_RESOLVE_REQUIRED
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)

from conftest import tenant_session_headers



def test_permission_enum_has_proposed_claims():
    assert Permission.OPERATOR_CONSOLE.value == "operator:console"
    assert Permission.OPERATOR_SUPPORT.value == "operator:support"
    assert Permission.OPERATOR_PROGRAM.value == "operator:program"
    assert Permission.OPERATOR_RESOLVE.value == "operator:resolve"
    assert Permission.ORG_MANAGE.value == "org:manage"
    assert Permission.ORG_OWN.value == "org:own"


def test_console_gate_rejects_roles_that_are_not_the_claim():
    assert console_allowed(["operator:console"]) is True
    assert console_allowed(["operator:console"], roles=["admin"], groups=["host"]) is True
    for permissions, roles, groups in (
        (["host:manage_tenants"], ["admin"], []),
        (["manage:tenant_settings"], [], []),
        (["full:access"], ["admin"], []),
        (["org:manage"], ["admin"], []),
        (["org:own"], [], []),
        (["operator:support"], ["admin"], ["renter"]),
        ([], ["admin"], ["host", "renter", "billing", "ir", "ir_export"]),
        ([], ["host"], ["host"]),
    ):
        assert console_allowed(permissions, roles=roles, groups=groups) is False


def test_claim_split_support_cannot_edit_suite_or_resolve():
    support = ["operator:console", "operator:support"]
    program = ["operator:console", "operator:program", "operator:resolve"]
    assert support_allowed(support) is True
    assert program_may_edit_suite(support) is False
    assert human_may_resolve(support) is False
    assert program_may_edit_suite(program) is True
    assert human_may_resolve(program) is True
    assert resolve_actor_allowed(support, service_purpose=True) is True
    assert resolve_actor_allowed([], service_purpose=False) is False


def test_plugins_are_static_and_unrelated_products_have_no_actions():
    assert registry_has_payments() is False
    hosts = plugin_by_id("hypermesh.hosts")
    assert hosts is not None
    assert "image_push" not in hosts["actions"]
    assert "firmware_push" not in hosts["actions"]
    for action in HOST_IMAGE_ACTIONS:
        assert host_action_allowed(action) is False
    assert host_action_allowed("sell_pause") is True


def test_durable_ban_is_not_suspend_or_soft_delete():
    book = BanBook()
    tenant = uuid.uuid4()
    user_id = uuid.uuid4()
    device_id = uuid.uuid4()
    with pytest.raises(NoUserSuspend):
        book.suspend(subject_kind="user", verb="sell_pause", subject_id=str(user_id))
    book.suspend(subject_kind="device", verb="sell_pause", subject_id=str(device_id))
    book.suspend(subject_kind="device", verb="sell_pause", subject_id=str(device_id))
    book.suspend(subject_kind="contract", verb="suspend", subject_id="contract-1")
    assert book.rows == []
    assert book.side_effects == []
    row = book.ban(
        tenant_id=tenant,
        subject_kind="user",
        subject_id=user_id,
        reason="abuse",
        created_by="op",
    )
    assert row.active is True
    assert book.suspend_log
    assert "deleted_at" not in book.side_effects
    assert not book.user_may_enter(tenant, user_id)
    lifted = book.lift(
        tenant_id=tenant,
        ban_id=row.id,
        lift_reason="reviewed",
        lifted_by="op",
    )
    assert lifted.active is False
    assert book.user_may_enter(tenant, user_id)
    assert any(entry["verb"] == "sell_pause" for entry in book.suspend_log)


def test_group_ban_does_not_fan_out_and_device_ban_blocks_doors():
    book = BanBook()
    tenant = uuid.uuid4()
    group_id = uuid.uuid4()
    member_id = uuid.uuid4()
    device_id = uuid.uuid4()
    book.ban(
        tenant_id=tenant,
        subject_kind="group",
        subject_id=group_id,
        reason="desk",
        created_by="op",
    )
    assert book.active_row(tenant, "user", member_id) is None
    assert book.group_grant_allowed(tenant, group_id) is False
    book.ban(
        tenant_id=tenant,
        subject_kind="device",
        subject_id=device_id,
        reason="box",
        created_by="op",
    )
    assert book.device_may_enroll(tenant, device_id) is False
    assert book.device_may_take_lease(tenant, device_id) is False
    assert book.device_may_schedule(tenant, device_id) is False
    assert len(book.rows) == 2


def test_mail_fails_closed_and_hides_the_link():
    secret_url = "https://spanopticon.internal/account/reset?token=super-secret"
    message = prepare_password_reset(email="a@example.com", action_url=secret_url)
    bare = MailForwarder(api_key="", domain="", sender="")
    missed = bare.send(message, user_id="user-1")
    assert missed.sent is False
    assert "super-secret" not in str(missed.public())
    assert missed.public()["detail"] == "message was not sent"
    quota = MailQuota()
    quota.sent_by_month[quota.month_key()] = quota.limit
    full = MailForwarder(
        api_key="key-test",
        domain="mg.example",
        sender="ops@example.com",
        quota=quota,
    )
    exhausted = full.send(message, user_id="user-1")
    assert exhausted.sent is False
    assert exhausted.public()["detail"] == "message was not sent"
    assert full.posted == []


@pytest.mark.asyncio
async def test_banned_device_refuses_enroll_lease_and_schedule_but_pause_is_not_a_ban(
    http_client, tenant_headers
):
    paused = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause"},
    )
    assert paused.status_code == 201, paused.text
    assert ban_book().rows == []

    ban_book().ban(
        tenant_id=MARKETPLACE_TENANT_ID,
        subject_kind="device",
        subject_id=FYBER_AGX_DEVICE_ID,
        reason="hold the box",
        created_by="op",
    )
    scheduled = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause"},
    )
    assert scheduled.status_code == 403
    assert scheduled.json()["detail"] == "device is banned"
    minted = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
        headers=tenant_headers,
    )
    assert minted.status_code == 403
    assert ban_book().suspend_log == []
