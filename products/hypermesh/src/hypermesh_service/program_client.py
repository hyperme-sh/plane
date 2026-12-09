"""AIuditor model-cert program hops: core suite + class envelopes.

Hypermesh remains the measurement and lease store. When
``AIUDITOR_SERVICE_URL`` is set, compact-cert reads suite membership from
``GET /api/v1/aiuditor/suite`` and lab scorecards post
``POST /api/v1/aiuditor/envelopes``. Local ``core_suite`` constants stay the
fallback when the URL is unset or the hop fails.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import httpx

from hypermesh_service.core_suite import resolve_core_suite as local_core_suite

logger = logging.getLogger(__name__)

SUITE_HOP_FAILED = "aiuditor suite hop failed"
ENVELOPE_HOP_FAILED = "aiuditor envelope hop failed"
SANDBOX_HOP_FAILED = "aiuditor admission sandbox hop failed"


class ProgramClient(Protocol):
    async def suite_for_class(
        self, *, tenant_id: uuid.UUID, class_id: str
    ) -> tuple[str, str] | None:
        """Return (pack_id, catalog_id) or None to use the local fallback."""

    async def record_envelope(
        self,
        *,
        tenant_id: uuid.UUID,
        class_id: str,
        catalog_id: str,
        file_hash: str,
        runtime: str,
        quant: str | None = None,
        context: int | None = None,
        fit: bool = True,
        decode_tok_s: float | None = None,
        thermal_c: float | None = None,
        lab_job_id: uuid.UUID | None = None,
        lab_device_id: uuid.UUID | None = None,
        lab_origin: str = "path_b",
        measured_at: datetime | None = None,
        binding_sha256: str | None = None,
        if_absent: bool = False,
        measurement_protocol: str | None = None, measurement: dict | None = None,
    ) -> bool:
        """Best-effort. True when AIuditor accepted the envelope."""

    async def envelope_for(
        self,
        *,
        tenant_id: uuid.UUID,
        class_id: str,
        catalog_id: str,
        measurement_protocol: str | None = None,
    ) -> dict[str, object] | None:
        """Return the class envelope row for compact-cert band check, or None."""

    async def record_admission_sandbox(
        self,
        *,
        tenant_id: uuid.UUID,
        admission_id: uuid.UUID,
        soak_passed: bool,
        assignment: dict | None = None,
        measured_at: str | None = None,
        egress_ok: bool | None = None,
        egress_reason: str | None = None,
    ) -> bool:
        """Best-effort. True when AIuditor accepted the sandbox report."""


class HttpProgramClient:
    def __init__(
        self,
        base_url: str,
        *,
        internal_token: str,
        additional_reader: tuple[uuid.UUID, str] | None = None,
        lab_report_key: str | None = None,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = internal_token
        self._additional_reader = additional_reader
        self._lab_report_key = lab_report_key if lab_report_key is not None else os.environ.get("AIUDITOR_LAB_REPORT_KEY", "")
        self._timeout = timeout_s
        self._transport = transport

    async def onboarding_state(self, *, tenant_id: uuid.UUID, class_id: str,
                               nonce: str) -> str:
        """Strict readiness path; never uses the legacy local-suite fallback."""
        from hypermesh_service.onboarding_program import probe_program

        return await probe_program(
            base_url=self._base, internal_token=self._read_token(tenant_id), tenant_id=tenant_id,
            class_id=class_id, nonce=nonce, timeout_s=self._timeout,
            transport=self._transport,
        )

    def _read_token(self, tenant_id: uuid.UUID) -> str:
        if self._additional_reader is not None and self._additional_reader[0] == tenant_id:
            return self._additional_reader[1]
        return self._token

    def _headers(self, tenant_id: uuid.UUID) -> dict[str, str]:
        return {
            "X-Tenant-ID": str(tenant_id),
            "X-Internal-Token": self._read_token(tenant_id),
        }

    async def suite_for_class(
        self, *, tenant_id: uuid.UUID, class_id: str
    ) -> tuple[str, str] | None:
        key = (class_id or "").strip()
        if not key:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.get(
                    f"{self._base}/api/v1/aiuditor/suite",
                    headers=self._headers(tenant_id),
                    params={"class_id": key},
                )
        except httpx.HTTPError:
            logger.warning("%s: transport error class_id=%s", SUITE_HOP_FAILED, key)
            return None
        if response.status_code >= 400:
            logger.warning(
                "%s: status=%s class_id=%s", SUITE_HOP_FAILED, response.status_code, key
            )
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, list) or not body:
            return None
        first = body[0]
        if not isinstance(first, dict):
            return None
        catalog_id = str(first.get("catalog_id") or "").strip()
        pack_id = str(first.get("pack_id") or "").strip()
        if not catalog_id:
            return None
        return (pack_id or local_core_suite(key)[0], catalog_id)

    async def record_envelope(
        self, *, tenant_id: uuid.UUID, class_id: str, catalog_id: str, file_hash: str,
        runtime: str, quant: str | None = None, context: int | None = None, fit: bool = True,
        decode_tok_s: float | None = None, thermal_c: float | None = None,
        lab_job_id: uuid.UUID | None = None, lab_device_id: uuid.UUID | None = None,
        lab_origin: str = "path_b", measured_at: datetime | None = None,
        binding_sha256: str | None = None, if_absent: bool = False,
        measurement_protocol: str | None = None, measurement: dict | None = None,
    ) -> bool:
        from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS, signed_request
        key = self._lab_report_key
        if (len(key) < 32 or key in (self._token, self._read_token(tenant_id), os.environ.get("HYPERMESH_INTERNAL_TOKEN"))
                or lab_job_id is None or lab_device_id is None or measured_at is None
                or measured_at.tzinfo is None or binding_sha256 is None):
            return False
        existing = None if if_absent else await self._envelope_state(
            tenant_id=tenant_id, class_id=class_id, catalog_id=catalog_id, measurement_protocol=measurement_protocol)
        if existing and lab_origin == "path_b" and existing.get("context") is not None:
            # A timed PATH_B sample does not remeasure qualified context capacity.
            return False
        revision = existing.get("revision") if existing else None
        if existing and (not isinstance(revision, str) or len(revision) != 64):
            return False
        payload = {"protocol_version": 1, "tenant_id": str(tenant_id),
            "origin": lab_origin, "job_id": str(lab_job_id), "device_id": str(lab_device_id),
            "binding_sha256": binding_sha256, "measured_at": measured_at.isoformat(),
            "issued_at": datetime.now(UTC).isoformat(),
            "mode": "replace" if existing else "create", "expected_revision": revision,
            "envelope": {"class_id": class_id, "catalog_id": catalog_id, "file_hash": file_hash,
                "runtime": runtime, "fit": fit, "quant": quant, "context": context,
                "decode_tok_s": decode_tok_s, "thermal_c": thermal_c}}
        if measurement_protocol is not None:
            if measurement_protocol not in SUSTAINED_PROTOCOLS or not measurement or context is None:
                return False
            payload.update(protocol_version=3 if measurement_protocol == "sustained-decode-v3" else 2,
                           measurement_protocol=measurement_protocol, measurement=measurement)
        try:
            content, signature = signed_request(payload, key)
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport,
                                         follow_redirects=False) as client:
                response = await client.post(
                    f"{self._base}/api/v1/aiuditor/envelopes" + ("/initial" if if_absent else ""),
                    headers={"X-Tenant-ID": str(tenant_id), "X-Lab-Signature": signature,
                             "Content-Type": "application/json",
                             **({"If-Match": f'"{revision}"'} if existing else {}),
                             **({"If-None-Match": "*"} if if_absent else {})}, content=content)
        except (httpx.HTTPError, ValueError):
            logger.warning("%s: invalid evidence or transport failure", ENVELOPE_HOP_FAILED)
            return False
        return 200 <= response.status_code < 300

    async def envelope_for(self, **kwargs):
        row = await self._envelope_state(**kwargs)
        return row if row and row.get("measurement_verified") is True else None

    async def _envelope_state(
        self,
        *,
        tenant_id: uuid.UUID,
        class_id: str,
        catalog_id: str,
        measurement_protocol: str | None = None,
    ) -> dict[str, object] | None:
        key = (class_id or "").strip()
        catalog = (catalog_id or "").strip()
        if not key or not catalog:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.get(
                    f"{self._base}/api/v1/aiuditor/envelopes",
                    headers=self._headers(tenant_id),
                    params={"class_id": key, **({"measurement_protocol": measurement_protocol} if measurement_protocol else {})},
                )
        except httpx.HTTPError:
            if measurement_protocol: raise RuntimeError("Certification program unavailable") from None
            logger.warning("%s: transport error class_id=%s", ENVELOPE_HOP_FAILED, key)
            return None
        if response.status_code >= 400:
            if measurement_protocol: raise RuntimeError("Certification program unavailable")
            return None
        try:
            body = response.json()
        except ValueError:
            if measurement_protocol: raise RuntimeError("Certification program response invalid") from None
            return None
        if not isinstance(body, list):
            if measurement_protocol: raise RuntimeError("Certification program response invalid")
            return None
        for row in body:
            if not isinstance(row, dict):
                continue
            if str(row.get("catalog_id") or "").strip() == catalog and (measurement_protocol is None or row.get("measurement_protocol") == measurement_protocol):
                return row
        return None

    async def record_admission_sandbox(
        self,
        *,
        tenant_id: uuid.UUID,
        admission_id: uuid.UUID,
        soak_passed: bool,
        assignment: dict | None = None,
        measured_at: str | None = None,
        egress_ok: bool | None = None,
        egress_reason: str | None = None,
    ) -> bool:
        from hypermesh_service.lab_reports import canonical
        import hashlib
        import hmac
        key = self._lab_report_key
        if (len(key) < 32 or key in [self._token, self._read_token(tenant_id), os.environ.get("HYPERMESH_INTERNAL_TOKEN"),
                os.environ.get("AIUDITOR_MODEL_ADMISSION_TOKEN")]
                or assignment is None or measured_at is None
                or assignment.get("tenant_id") != str(tenant_id)
                or assignment.get("admission_id") != str(admission_id)):
            return False
        payload = {**assignment, "soak_passed": soak_passed,
            "egress_ok": egress_ok, "egress_reason": egress_reason,
            "measured_at": measured_at, "issued_at": datetime.now(UTC).isoformat()}
        content = canonical(payload)
        signature = hmac.new(key.encode(), b"aiuditor.admission-sandbox.v1\n" + content, hashlib.sha256).hexdigest()
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(
                    f"{self._base}/api/v1/aiuditor/admissions/{admission_id}/sandbox",
                    headers={"X-Tenant-ID": str(tenant_id), "X-Lab-Signature": signature,
                             "Content-Type": "application/json"},
                    content=content,
                )
        except httpx.HTTPError:
            logger.warning(
                "%s: transport error admission_id=%s",
                SANDBOX_HOP_FAILED,
                admission_id,
            )
            return False
        if response.status_code >= 400:
            logger.warning(
                "%s: status=%s admission_id=%s",
                SANDBOX_HOP_FAILED,
                response.status_code,
                admission_id,
            )
            return False
        return True


@dataclass
class LocalProgramClient:
    """No AIuditor URL. Suite falls through to core_suite constants; envelopes local."""

    suite_calls: list[dict[str, object]] = field(default_factory=list)
    envelope_calls: list[dict[str, object]] = field(default_factory=list)
    envelopes: dict[tuple[str, str], dict[str, object]] = field(default_factory=dict)
    sandbox_calls: list[dict[str, object]] = field(default_factory=list)

    async def suite_for_class(
        self, *, tenant_id: uuid.UUID, class_id: str
    ) -> tuple[str, str] | None:
        self.suite_calls.append({"tenant_id": tenant_id, "class_id": class_id})
        return None

    async def record_envelope(
        self,
        *,
        tenant_id: uuid.UUID,
        class_id: str,
        catalog_id: str,
        file_hash: str,
        runtime: str,
        quant: str | None = None,
        context: int | None = None,
        fit: bool = True,
        decode_tok_s: float | None = None,
        thermal_c: float | None = None,
        lab_job_id: uuid.UUID | None = None,
        lab_device_id: uuid.UUID | None = None,
        lab_origin: str = "path_b",
        measured_at: datetime | None = None,
        binding_sha256: str | None = None,
    ) -> bool:
        row = {
            "tenant_id": tenant_id,
            "class_id": class_id,
            "catalog_id": catalog_id,
            "file_hash": file_hash,
            "runtime": runtime,
            "quant": quant,
            "context": context,
            "fit": fit,
            "decode_tok_s": decode_tok_s,
            "thermal_c": thermal_c,
        }
        self.envelope_calls.append(row)
        self.envelopes[(class_id, catalog_id)] = row
        return True

    async def envelope_for(
        self,
        *,
        tenant_id: uuid.UUID,
        class_id: str,
        catalog_id: str,
    ) -> dict[str, object] | None:
        del tenant_id
        return self.envelopes.get((class_id, catalog_id))

    async def record_admission_sandbox(
        self,
        *,
        tenant_id: uuid.UUID,
        admission_id: uuid.UUID,
        soak_passed: bool,
        assignment: dict | None = None,
        measured_at: str | None = None,
        egress_ok: bool | None = None,
        egress_reason: str | None = None,
    ) -> bool:
        self.sandbox_calls.append(
            {
                "tenant_id": tenant_id,
                "admission_id": admission_id,
                "soak_passed": soak_passed,
                "assignment": assignment,
                "measured_at": measured_at,
                "egress_ok": egress_ok,
                "egress_reason": egress_reason,
            }
        )
        return True


async def pick_core_suite(
    client: ProgramClient,
    *,
    tenant_id: uuid.UUID,
    class_id: str | None,
) -> tuple[str, str]:
    """Prefer AIuditor suite membership; fall back to local pack-v1 constants."""

    key = (class_id or "").strip()
    remote = await client.suite_for_class(tenant_id=tenant_id, class_id=key)
    if remote is not None:
        return remote
    return local_core_suite(key)


def resolve_program_client(override: ProgramClient | None = None) -> ProgramClient:
    if override is not None:
        return override
    base = (os.environ.get("AIUDITOR_SERVICE_URL") or "").strip()
    token = (os.environ.get("AIUDITOR_INTERNAL_TOKEN") or "").strip()
    if base:
        tenant = os.environ.get("AIUDITOR_ADDITIONAL_PROGRAM_READ_TENANT_ID", "").strip()
        additional_token = os.environ.get("AIUDITOR_ADDITIONAL_PROGRAM_READ_TOKEN", "").strip()
        additional_reader = None
        if tenant or additional_token:
            if not additional_token or additional_token == token:
                raise ValueError("Additional AIuditor program reader requires a distinct credential")
            additional_reader = (uuid.UUID(tenant), additional_token)
        return HttpProgramClient(base, internal_token=token, additional_reader=additional_reader)
    return LocalProgramClient()
