"""Tenant provider selection, rotation and reset in Plane transactions."""
import base64
import hashlib
import json
import os
import re
import secrets
from typing import Literal
from uuid import UUID, uuid4

from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/hypermesh/internal/storage")
NO_STORE = {"Cache-Control": "no-store"}


def authorize(request, name):
    credential = os.getenv(name, "").strip()
    guard_credential(credential, name)
    if not credential:
        raise HTTPException(503, "Storage operation unavailable")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(
        headers[0].encode(), f"Bearer {credential}".encode()
    ):
        raise HTTPException(403, "Storage credential required")


class Provider(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["s3", "azure_blob"]
    is_enabled: bool
    region: str = Field(max_length=128)
    aws_access_key: str | None = None
    aws_secret_key: str | None = None
    aws_bucket_name: str | None = None
    azure_connection_string: str | None = None
    azure_container_name: str | None = None
    updated_by_user_id: str | None = Field(default=None, min_length=1, max_length=64)


FIELDS = ("tenant_id", "provider", "is_enabled", "region", "aws_access_key", "aws_secret_key",
    "aws_bucket_name", "azure_connection_string", "azure_container_name", "updated_by_user_id")


def fingerprint(value: dict) -> str:
    content = {key: str(value[key]) if key == "tenant_id" else value[key] for key in FIELDS}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def decide(rows: list[dict], desired: dict, previous: str | None) -> str:
    if previous is not None and not re.fullmatch(r"[a-f0-9]{64}", previous):
        raise ValueError("Invalid previous configuration digest")
    if not rows:
        if previous is not None:
            raise ValueError("Previously managed configuration is missing")
        return "insert"
    if len(rows) != 1:
        raise ValueError("Existing tenant configuration requires administrator action")
    row = rows[0]
    if (str(row["tenant_id"]) != desired["tenant_id"] or row["provider"] != "azure_blob"
            or row["updated_by_user_id"] is not None or row["is_enabled"] is not True):
        raise ValueError("Existing tenant configuration is not deployment-owned")
    current = fingerprint(row)
    if current == fingerprint(desired):
        return "unchanged"
    if previous != current:
        raise ValueError("Tenant provider configuration has changed")
    # Credential rotation may not move existing objects to another namespace.
    old_account = re.search(r"(?:^|;)AccountName=([^;]+)(?:;|$)", row["azure_connection_string"] or "")
    new_account = re.search(r"(?:^|;)AccountName=([^;]+)(?:;|$)", desired["azure_connection_string"])
    if (not old_account or old_account.group(1) != new_account.group(1)
            or row["azure_container_name"] != desired["azure_container_name"]):
        raise ValueError("Provider namespace migration requires administrator action")
    return "update"


def validate_provider(configuration: Provider) -> None:
    # Network administrators can configure only public-cloud storage endpoints,
    # never use provider configuration to send requests to internal services.
    if configuration.provider == 'azure_blob':
        connection = configuration.azure_connection_string
        container = configuration.azure_container_name
        try:
            if not isinstance(connection, str) or len(connection) > 4096:
                raise ValueError()
            parts = [part.split('=', 1) for part in connection.rstrip(';').split(';')]
            if any(len(part) != 2 for part in parts) or len({part[0] for part in parts}) != len(parts):
                raise ValueError()
            fields = dict(parts)
            if (set(fields) != {'DefaultEndpointsProtocol','AccountName','AccountKey','EndpointSuffix'}
                    or fields['DefaultEndpointsProtocol'] != 'https' or fields['EndpointSuffix'] != 'core.windows.net'
                    or not re.fullmatch('[a-z0-9]{3,24}', fields['AccountName'])
                    or len(base64.b64decode(fields['AccountKey'], validate=True)) != 64
                    or not isinstance(container, str) or not re.fullmatch('[a-z0-9](?:[a-z0-9]|-(?!-)){1,61}[a-z0-9]', container)):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, 'Explicit public Azure account and private container configuration required') from None
    else:
        if (not re.fullmatch('[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+', configuration.region)
                or not isinstance(configuration.aws_bucket_name, str)
                or not re.fullmatch('[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', configuration.aws_bucket_name)
                or not configuration.aws_access_key or not configuration.aws_secret_key):
            raise HTTPException(400, 'Explicit AWS account, region and bucket configuration required')


def transact(request, tenant, operation):
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Storage persistence unavailable")
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"), {"id": str(tenant)})
            result = operation(db)
    except SQLAlchemyError:
        # Bound parameters may contain private provider material.
        raise HTTPException(503, "Storage persistence unavailable") from None
    return JSONResponse(jsonable_encoder(result), headers=NO_STORE)


def locked_rows(db, tenant):
    bind = {"tenant": tenant}
    if db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"), bind) is None:
        raise HTTPException(404, "Unknown storage tenant")
    return db.execute(text(
        "SELECT * FROM storage_settings WHERE tenant_id=:tenant FOR UPDATE"
    ), bind).mappings().all()


def audit(db, tenant, actor, action, identifier):
    db.execute(text("""
        INSERT INTO operator_audit(id,tenant_id,actor,action,target_kind,target_id,reason,created_at)
        VALUES (:id,:tenant,:actor,:action,'storage_settings',:target,'provider selection',now())
    """), {"id": uuid4(), "tenant": tenant, "actor": actor, "action": action, "target": str(identifier)})


def save(db, tenant, values, identifier):
    if values["is_enabled"]:
        db.execute(text("""
            UPDATE storage_settings SET is_enabled=false,updated_at=now()
            WHERE tenant_id=:tenant AND is_enabled AND id<>:id
        """), {"tenant": tenant, "id": identifier})
    db.execute(text("""
        INSERT INTO storage_settings(id,tenant_id,provider,is_enabled,region,aws_access_key,
            aws_secret_key,aws_bucket_name,azure_connection_string,azure_container_name,updated_by_user_id)
        VALUES (:id,:tenant_id,:provider,:is_enabled,:region,:aws_access_key,
            :aws_secret_key,:aws_bucket_name,:azure_connection_string,:azure_container_name,:updated_by_user_id)
        ON CONFLICT (tenant_id,provider) DO UPDATE SET
            is_enabled=excluded.is_enabled,region=excluded.region,aws_access_key=excluded.aws_access_key,
            aws_secret_key=excluded.aws_secret_key,aws_bucket_name=excluded.aws_bucket_name,
            azure_connection_string=excluded.azure_connection_string,
            azure_container_name=excluded.azure_container_name,
            updated_by_user_id=excluded.updated_by_user_id,updated_at=now()
    """), {**values, "id": identifier, "tenant_id": tenant})
    audit(db, tenant, values["updated_by_user_id"] or "deployment", "configure", identifier)


def configure(db, tenant, provider, deployment, previous):
    validate_provider(provider)
    values = provider.model_dump()
    values["tenant_id"] = str(tenant)
    if provider.provider == "s3":
        values.update(azure_connection_string=None, azure_container_name=None)
    else:
        values.update(aws_access_key=None, aws_secret_key=None, aws_bucket_name=None)
    rows = locked_rows(db, tenant)
    if deployment:
        if (provider.provider != "azure_blob" or not provider.is_enabled
                or provider.updated_by_user_id is not None or provider.region):
            raise HTTPException(422, "Invalid deployment settings")
        try:
            action = decide(rows, values, previous)
        except ValueError:
            raise HTTPException(409, "Provider configuration conflict") from None
    elif not (provider.updated_by_user_id or "").strip() or previous is not None:
        raise HTTPException(422, "Administrator identity required")
    else:
        action = "configure"
    identifier = next((row["id"] for row in rows if row["provider"] == provider.provider), None) or uuid4()
    if action != "unchanged":
        save(db, tenant, values, identifier)
    if deployment:
        return {"changed": action != "unchanged", "sha256": fingerprint(values)}
    return {"id": identifier}


@router.post("/{tenant}/providers/{mode}")
async def write_provider(tenant: UUID, mode: Literal["configure", "deploy"], request: Request,
                         previous: str | None = None):
    deployment = mode == "deploy"
    authorize(request, "PLANE_STORAGE_DEPLOY_TOKEN" if deployment else "PLANE_STORAGE_ADMIN_TOKEN")
    # Do not let request validation errors echo credentials.
    try:
        provider = Provider.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "Invalid provider settings") from None
    from fastapi.concurrency import run_in_threadpool
    return await run_in_threadpool(
        transact, request, tenant, lambda db: configure(db, tenant, provider, deployment, previous)
    )


@router.get("/{tenant}/providers")
def providers(tenant: UUID, request: Request, active: bool = False):
    authorize(request, "PLANE_STORAGE_READ_TOKEN" if active else "PLANE_STORAGE_ADMIN_TOKEN")

    def read(db):
        rows = db.execute(text("""
            SELECT * FROM storage_settings WHERE tenant_id=:tenant AND (:all_rows OR is_enabled)
            ORDER BY provider
        """), {"tenant": tenant, "all_rows": not active}).mappings()
        result = [dict(row) for row in rows]
        if not active:
            for row in result:
                for key in ("aws_access_key", "aws_secret_key", "azure_connection_string"):
                    if row[key] is not None:
                        row[key] = "****"
        return result

    return transact(request, tenant, read)


@router.delete("/{tenant}/providers/{identifier}")
def reset_provider(tenant: UUID, identifier: UUID, request: Request):
    authorize(request, "PLANE_STORAGE_ADMIN_TOKEN")
    actor = request.headers.get("x-storage-actor", "").strip()
    if not actor or len(actor) > 64:
        raise HTTPException(422, "Administrator identity required")

    def reset(db):
        locked_rows(db, tenant)
        found = db.scalar(text("""
            UPDATE storage_settings SET is_enabled=false,updated_by_user_id=:actor,updated_at=now(),
                aws_access_key=NULL,aws_secret_key=NULL,aws_bucket_name=NULL,
                azure_connection_string=NULL,azure_container_name=NULL
            WHERE tenant_id=:tenant AND id=:id RETURNING id
        """), {"tenant": tenant, "id": identifier, "actor": actor})
        if not found:
            raise HTTPException(404, "Unknown provider")
        audit(db, tenant, actor, "reset", identifier)
        return {"id": identifier}

    return transact(request, tenant, reset)
