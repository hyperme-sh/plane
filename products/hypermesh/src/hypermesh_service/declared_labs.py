"""Reconcile explicitly configured TEST lab authority during normal heartbeats."""
from __future__ import annotations

import logging
import os
import uuid
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hypermesh_service import lab_hosts
from hypermesh_service.certification_convergence import prepare_device_cert_convergence

log = logging.getLogger(__name__)

ADMISSION_DEFERRALS = {
    'Lab designation requires an idle enrolled model host': 'host-not-idle',
    'Fresh certification or accepted sustained-capable host required before lab designation': 'sustained-prerequisites',
    'Declared lab bootstrap waits for selling holds': 'selling-hold',
    'Reconcile host work before changing lab designation': 'pending-host-work',
    'Lab designation was superseded': 'superseded',
    'Lab designation state unavailable': 'owner-store-unavailable',
}


class HostDeclaration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tenant_id: uuid.UUID
    device_id: uuid.UUID
    request_id: uuid.UUID
    class_id: Literal['nx-volume', 'agx-large']


class DeclarationSet(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal[1]
    network: str = Field(min_length=1, max_length=254)
    hosts: list[HostDeclaration] = Field(max_length=256)


def declared_host(device):
    if os.environ.get('HYPERMESH_DEPLOYMENT_TIER') != 'test':
        return None
    raw = os.environ.get('HYPERMESH_TEST_LAB_BOOTSTRAP', '')
    if not raw:
        return None
    if len(raw) > 131072:
        raise ValueError('TEST lab configuration is too large')
    config = DeclarationSet.model_validate_json(raw)
    if config.network != lab_hosts.configured_network():
        raise ValueError('TEST lab configuration network differs')
    keys = [(item.tenant_id, item.device_id) for item in config.hosts]
    requests = [item.request_id for item in config.hosts]
    if len(set(keys)) != len(keys) or len(set(requests)) != len(requests):
        raise ValueError('TEST lab configuration repeats an identity')
    return next((item for item in config.hosts
                 if item.tenant_id == device.tenant_id and item.device_id == device.id
                 and item.class_id == device.class_id), None)


async def reconcile(store, device, *, now) -> bool | None:
    """Only a deployment-owned declaration can grant this authority.

    Reuse the locked, audited owner transaction and all idle/workload checks.
    A removed or superseded designation is not recreated by replaying its ID.
    Return False for a matched declaration awaiting admission and None when
    no designation is needed. Deferrals keep the heartbeat available.
    """
    declaration = None
    try:
        declaration = declared_host(device)
        if device.lab:
            return None
        managed = declaration is None
        if managed:
            from hypermesh_service import managed_lab_fixture as fixture
            if not fixture.matches(device):
                return None
            declaration = fixture.request_id(device)
        # Clear expired certification work before the locked owner transaction
        # checks for pending work, and before this heartbeat can offer new work.
        prepare_device_cert_convergence(store, device, now=now)
        if managed:
            body = lab_hosts.LabDesignation(request_id=declaration, expected_lab=False, lab=True,
                reason="Declared TEST managed lab fixture")
            async with lab_hosts.transaction(device.tenant_id) as session:
                await lab_hosts.change(session, device.tenant_id, device.id, body, fixture.ACTOR,
                    managed_fixture=True, expected_class_id=device.class_id)
            return True
        body = lab_hosts.LabDesignation(request_id=declaration.request_id,
            expected_lab=False, lab=True, reason='Declared TEST sustained lab bootstrap')
        async with lab_hosts.transaction(device.tenant_id) as session:
            await lab_hosts.change(session, device.tenant_id, device.id, body,
                'plane:test-lab-bootstrap:v1', required_protocol='sustained-decode-v2',
                expected_class_id=declaration.class_id)
        return True
    except (ValueError, ValidationError):
        log.warning('TEST lab bootstrap deferred: invalid declaration')
    except HTTPException as exc:
        if exc.status_code not in {403, 404, 409, 503}:
            raise
        detail = exc.detail if isinstance(exc.detail, str) else None
        reason = ADMISSION_DEFERRALS.get(detail, 'owner-admission-refused')
        log.info('TEST lab bootstrap deferred: %s', reason)
        if exc.status_code == 409 and reason == 'superseded':
            # The retained request cannot restore an operator-removed designation.
            return None
    return False if declaration is not None else None
