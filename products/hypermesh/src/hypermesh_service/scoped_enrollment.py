"""Consume a token for one predeclared physical Host without replacing a device."""

import base64
import hmac
import json
import os
import re
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from hypermesh_service.domain.models import (
    Device, SellState, hash_enroll_token, new_enroll_token, token_prefix,
)
from hypermesh_service.experimental_classes import require_experimental_admission
from hypermesh_service.models import HypermeshDevice
from hypermesh_service.persist import OWNER_TENANT_SQL
from hypermesh_service.transactional_events import enqueue_projection_event, transition

SERIAL_PREFIX = 'managed-fleet:'
SHARED_SERIAL_PREFIX = SERIAL_PREFIX + 'shared:'
ALIAS_PATTERN = r'[a-z0-9]+(?:-[a-z0-9]+)*'


class ScopedEnrollment(BaseModel):
    synthetic_terms_version: str | None = Field(default=None, max_length=128)
    host_name: str = Field(max_length=100, pattern=f'^{ALIAS_PATTERN}$')
    wg_public_key: str = Field(min_length=44, max_length=44)
    enroll_token: str = Field(min_length=8, max_length=256)
    device_secret_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    credential_prefix: str = Field(pattern=r'^[a-zA-Z0-9_-]{8}$')


def managed_alias(serial):
    return serial.removeprefix(SERIAL_PREFIX).removeprefix('shared:')


def validate_managed_serial(serial, role):
    if serial.startswith(SERIAL_PREFIX) and (
        role != 'host'
        or not re.fullmatch(ALIAS_PATTERN, managed_alias(serial))
        or len(managed_alias(serial)) > 100
    ):
        raise HTTPException(422, 'Managed fleet serial requires a canonical host alias')


def require_managed_scope(tenant_id, organization_id, serial, class_id):
    from hypermesh_service.strix_vulkan import require_halo_class

    require_halo_class(serial, class_id)
    raw = os.environ.get('HYPERMESH_MANAGED_FLEET_BINDING')
    if not raw:
        raise HTTPException(403, 'Managed fleet enrollment is disabled')
    try:
        binding = json.loads(raw)
        if not isinstance(binding, dict) or binding.keys() != {'tenant_id', 'host_org_id', 'aliases', 'shared_aliases'}:
            raise ValueError
        aliases = binding['aliases']
        shared = binding['shared_aliases']
        tenant = UUID(binding['tenant_id'])
        organization = UUID(binding['host_org_id'])
        if not tenant.int or not organization.int or not isinstance(aliases, list) or not aliases or any(
            not isinstance(value, str) or not re.fullmatch(ALIAS_PATTERN, value) for value in aliases
        ) or len(set(aliases)) != len(aliases) or not isinstance(shared, list) or any(
            not isinstance(value, str) or value not in aliases for value in shared
        ) or len(set(shared)) != len(shared):
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(503, 'Invalid managed fleet enrollment configuration') from None
    alias = managed_alias(serial)
    if (tenant_id != tenant or organization_id != organization or alias not in aliases
            or (alias in shared) != serial.startswith(SHARED_SERIAL_PREFIX)):
        raise HTTPException(403, 'Host is outside the managed fleet scope')


def remint_pending_token(session_factory, tenant_id, device_id, organization_id):
    """An interrupted deploy can recover the pending row without replacing a host."""
    with session_factory() as session:
        session.execute(text(OWNER_TENANT_SQL), {'tid': str(tenant_id)})
        row = session.scalar(select(HypermeshDevice).where(
            HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == device_id,
            HypermeshDevice.host_org_id == organization_id,
        ).with_for_update())
        if row is None or not row.serial.startswith(SERIAL_PREFIX) or row.archived_at is not None:
            raise HTTPException(404, 'Managed fleet enrollment not found')
        if row.enrolled:
            raise HTTPException(409, 'Device is already enrolled')
        require_managed_scope(tenant_id, organization_id, row.serial, row.class_id)
        require_experimental_admission(row.class_id)
        token = new_enroll_token()
        row.enroll_token_hash = hash_enroll_token(token)
        row.enroll_token_prefix = token_prefix(token)
        session.commit()
        return token


def enroll_scoped(session_factory, tenant_id, device_id, body):
    try:
        decoded = base64.b64decode(body.wg_public_key, validate=True)
    except ValueError:
        decoded = b''
    if len(decoded) != 32 or not any(decoded):
        raise HTTPException(422, 'Invalid WireGuard public key')

    presented = hash_enroll_token(body.enroll_token)
    try:
        with session_factory() as session:
            session.execute(text(OWNER_TENANT_SQL), {'tid': str(tenant_id)})
            row = session.scalar(select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant_id,
                HypermeshDevice.id == device_id,
            ).with_for_update())
            if (
                row is None or row.role != 'host' or row.archived_at is not None
                or not row.serial.startswith(SERIAL_PREFIX) or managed_alias(row.serial) != body.host_name
            ):
                raise HTTPException(401, 'Invalid scoped enrollment')
            if body.synthetic_terms_version or (
                row.serial.startswith(SHARED_SERIAL_PREFIX) and os.getenv("PLANE_TEST_LAB_CONTROLLER_SPKI")
            ):
                from hypermesh_service.lab_controller import verify_fixture
                verify_fixture(session, row, body, presented)
            if row.enrolled:
                if (
                    hmac.compare_digest(row.enroll_token_used_hash or '', presented)
                    and hmac.compare_digest(row.device_secret_hash or '', body.device_secret_sha256)
                    and row.host_name == body.host_name and row.wg_public_key == body.wg_public_key
                    and row.credential_prefix == body.credential_prefix
                ):
                    require_managed_scope(tenant_id, row.host_org_id, row.serial, row.class_id)
                    return False
                raise HTTPException(409, 'Device is already enrolled')
            if not hmac.compare_digest(row.enroll_token_hash or '', presented):
                raise HTTPException(401, 'Invalid scoped enrollment')
            require_managed_scope(tenant_id, row.host_org_id, row.serial, row.class_id)
            require_experimental_admission(row.class_id)
            conflict = session.scalar(select(HypermeshDevice.id).where(
                HypermeshDevice.tenant_id == tenant_id,
                HypermeshDevice.id != device_id,
                HypermeshDevice.archived_at.is_(None),
                HypermeshDevice.enrolled.is_(True),
                func.lower(HypermeshDevice.host_name) == body.host_name,
            ).limit(1))
            if conflict is not None:
                raise HTTPException(409, 'Host name already enrolled')

            row.host_name = body.host_name
            row.wg_public_key = body.wg_public_key
            row.enroll_token_used_hash = presented
            row.enroll_token_hash = None
            row.device_secret_hash = body.device_secret_sha256
            row.credential_prefix = body.credential_prefix
            row.enrolled = True
            payload = Device.model_validate(row, from_attributes=True).model_dump(mode='json')
            # The public serializer excludes the credential hashes needed for the event key.
            payload.update(enroll_token_used_hash=presented, device_secret_hash=body.device_secret_sha256)
            with transition('devices', device_id):
                enqueue_projection_event(session, 'devices', payload)
            session.commit()
    except IntegrityError:
        raise HTTPException(409, 'Host name or WireGuard key already registered') from None
    return True
