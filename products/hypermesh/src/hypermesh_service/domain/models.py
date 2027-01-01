"""Tenant-scoped Hypermesh control-plane models.

Two lease kinds stay distinct: P1 is a reserved certified box, P2 is a
certified loaded catalog instance. Event payloads never include raw enroll
tokens, payment credentials, host private keys, or renter prompts.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal, Never

from hypermesh_service.benchmark_matrix import Measurement
from hypermesh_service.certification_shape import CertificationShape
from hypermesh_service.runtime_images import runtime_image

from pydantic import BaseModel, ConfigDict, Field, StrictBool, computed_field, field_validator, model_validator


class HardwareClassId(StrEnum):
    NX_VOLUME = "nx-volume"
    AGX_LARGE = "agx-large"
    THOR = "thor"
    HALO_395 = "amd-ryzen-ai-max-395"
    HALO_495 = "amd-ryzen-ai-max-495"
    APPLE = "apple-silicon"
    ROCK_5 = "radxa-rock-5"
    ORION = "radxa-orion-o6n"
    RENESAS = "renesas-rz-v2h"
    RENESAS_16 = "renesas-rz-v2h-16gb"
    ROCK_ITX_16 = "radxa-rock-5-itx-plus-16gb"
    ROCK_ITX_32 = "radxa-rock-5-itx-plus-32gb"
    DRAGON_16 = "radxa-dragon-q8b-16gb"
    DRAGON_32 = "radxa-dragon-q8b-32gb"


class PathBState(StrEnum):
    UNCERTIFIED = "uncertified"
    GREEN = "green"
    SUSPENDED = "suspended"

    @classmethod
    def _missing_(cls, value):
        if value == "never-run":
            return cls.UNCERTIFIED
        return None


HostCertificationState = Annotated[PathBState, Field(title="Host certification status")]
HostCertificationTime = Annotated[datetime | None, Field(title="Last Host certification time")]


def owner_closure_pending(device) -> bool:
    return getattr(device, "owner_close_requested_at", None) is not None


def placement_blocked(device, *, already_claimed: bool = False) -> bool:
    return not already_claimed and owner_closure_pending(device)


class SellState(StrEnum):
    """Host-reported sell posture. Not Path B. Do not invent from path_b_state."""

    SELLING = "selling"
    PAUSED = "paused"
    DRAINING = "draining"
    OFF = "off"
    NA = "n/a"


# Legacy installers require the original n/a value in onboarding responses.
MARKETPLACE_SELL_STATES = (SellState.SELLING, SellState.NA)


class LoadedInstanceState(StrEnum):
    NONE = "none"
    GREEN = "green"
    FAILED = "failed"


class LeaseKind(StrEnum):
    P1_HARDWARE = "p1_hardware"
    P2_LOADED_MODEL = "p2_loaded_model"


class ProtectionMode(StrEnum):
    PHYSICAL_MEMORY = "physical_memory"
    CONFIDENTIAL_EXECUTION = "confidential_execution"


class LeaseStatus(StrEnum):
    OFFERED = "offered"
    PAID = "paid"
    STARTING = "starting"
    ACTIVE = "active"
    ENDED = "ended"
    FAILED = "failed"
    REFUNDED = "refunded"
    SUSPENDED = "suspended"


class TicketPurpose(StrEnum):
    """Who the signed lease ticket is for. Not a Keycloak role."""

    RENTER = "renter"
    IR = "ir"
    SERVICE = "service"


class JobKind(StrEnum):
    PATH_B = "path_b"  # Lab envelope soak. Catalog tagging only from lab scorecards.
    COMPACT_CERT = "compact_cert"  # Enrolled host core-suite check. Does not tag catalog.
    LAB_PULL = "lab_pull"  # Lab host weight pull for a soak. Plane never downloads.
    INSTANCE_CHECK = "instance_check"
    LEASE_START = "lease_start"
    MODEL_EVICT = "model_evict"
    LEASE_STOP = "lease_stop"
    SELL_PAUSE = "sell_pause"


# Certification v1 has its own frozen enum. Agent-channel operations can grow
# without changing the published certification wire contract.
EventJobKindV1 = StrEnum("JobKind", {
    "PATH_B": "path_b", "COMPACT_CERT": "compact_cert", "LAB_PULL": "lab_pull",
    "INSTANCE_CHECK": "instance_check", "LEASE_START": "lease_start",
    "LEASE_STOP": "lease_stop", "SELL_PAUSE": "sell_pause",
})


# Cert grains deferred behind lease / sell jobs on the agent pull channel.
CERT_JOB_KINDS = frozenset({JobKind.PATH_B, JobKind.COMPACT_CERT, JobKind.LAB_PULL})


class TunnelStatus(StrEnum):
    ALLOCATED = "allocated"
    REVOKED = "revoked"


class JobStatus(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


THIN_SUITE_ID = "thin-v1"
LEGACY_STUB_SUITE_ID = "stub-suite-v1"


def resolve_path_b_suite_id(
    class_id: str | None,
    class_suite: str | None = None,
    requested: str | None = None,
) -> str:
    """thin-v1 is the AGX host-class suite only. Host treats empty suite_id as thin-v1.

    Job result stays ``image_hash``. the host job body carries the runtime ``image_ref``.
    Heartbeat stays optional ``loaded_model_hash``. Do not rename those fields.
    """

    leftover = not requested or requested == LEGACY_STUB_SUITE_ID
    if class_id == HardwareClassId.AGX_LARGE:
        return THIN_SUITE_ID
    if leftover or requested == THIN_SUITE_ID:
        suite = (class_suite or "").strip()
        if suite in {THIN_SUITE_ID, LEGACY_STUB_SUITE_ID}:
            return ""
        return suite
    return requested


class PlaneRole(StrEnum):
    """Pinned by spanopticon on token mint / device create. Binary on disk is not the role."""

    HOST = "host"
    GATEWAY = "gateway"
    PLANE = "plane"


class HostType(StrEnum):
    """What this box can be scheduled for.

    model is the default on a new row. supervisor enrolls and heartbeats
    and is not offered a weight. A missing or unknown type is not offered
    and cannot start a model lease. host_type is not a certification result.
    """

    MODEL = "model"
    SUPERVISOR = "supervisor"


def offers_model_lease(host_type: HostType | str | None) -> bool:
    """True only for an explicit model host.

    supervisor stays out of offers. A missing or unknown type fails closed.
    """

    if host_type is None:
        return False
    try:
        return HostType(host_type) is HostType.MODEL
    except ValueError:
        return False


class PathAAttest(BaseModel):
    """Platform-defined purchase, SKU, and image attest."""

    # Host agent does not invent this. Keep that note out of OpenAPI.

    sku: str = Field(..., min_length=1, max_length=128)
    vendor: str = Field(..., min_length=1, max_length=64)
    module: str = Field(..., min_length=1, max_length=64)
    image_hash: str | None = Field(default=None, max_length=128)
    intake_result: str = Field(default="accepted", max_length=64)
    identity: str = Field(..., min_length=1, max_length=128)
    approved_shape_signature: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")


class HardwareClass(BaseModel):
    id: str
    tenant_id: uuid.UUID
    vendor: str
    sku: str
    module: str
    memory_gb: int
    public_sku: bool
    path_b_suite_id: str
    hourly_rate_cents: int = Field(..., ge=0)
    advertised_envelope: str | None = None
    tokens_per_sec: None = None

    def to_event_payload(self) -> dict[str, object]:
        return {
            "class_id": self.id,
            "vendor": self.vendor,
            "sku": self.sku,
            "module": self.module,
            "memory_gb": self.memory_gb,
            "public_sku": self.public_sku,
        }


class PortalTunnelStatus(StrEnum):
    """Latest tunnel for a host desk. Not the agent or gateway key view."""

    NONE = "none"
    ALLOCATED = "allocated"
    REVOKED = "revoked"


class CertifiedRuntimeResult(BaseModel):
    job_id: uuid.UUID
    verdict: Literal["passed", "failed"]
    completed_at: datetime
    runtime_image_id: str
    runtime_manifest_digest: str | None = None
    jetson_l4t_release: str | None = None


class CertificationProgress(BaseModel):
    """Current action and latest recorded benchmark verdict for a host."""

    state: Literal["certified", "pending", "retry_scheduled", "waiting", "blocked", "unsupported"]
    reason: str | None = None
    retry_at: datetime | None = None
    last_verdict: Literal["passed", "failed"] | None = None
    last_verdict_at: datetime | None = None
    runtime_result: CertifiedRuntimeResult | None = None


class HostBuildStatus(BaseModel):
    channel: Literal["test", "prod"]
    version: str
    commit: str
    number: int


class HostStatus(BaseModel):
    """Portal box health. Status green/red is pass/fail, never the brand color."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    class_id: str
    host_org_id: uuid.UUID
    serial: str
    host_name: str | None = None
    archived_at: datetime | None = None
    path_b_state: HostCertificationState
    sell_state: SellState = SellState.NA
    reboot_required: bool = False
    lab: bool = False
    site_id: str | None = None
    enrolled: bool
    last_heartbeat_at: datetime | None = None
    last_path_b_at: HostCertificationTime = None
    environment_changed_at: datetime | None = None
    observed_environment_hash: str | None = None
    certified_environment_hash: str | None = None
    certification_fresh: bool | None = None
    certification_expires_at: datetime | None = None
    certification_progress: CertificationProgress | None = None
    certification_block_category: str | None = Field(
        default=None,
        description=(
            "Fixed vocabulary for why this host is not placement-green. "
            "certified when fresh; otherwise a stable category for automation."
        ),
    )
    stale: bool = Field(
        default=False,
        description=(
            "True when last_heartbeat_at is older than the fleet heartbeat window. "
            "A missing heartbeat is not stale. Stale blocks new offers and new "
            "lease starts only."
        ),
    )
    health_received_at: datetime | None = Field(
        default=None,
        description="When this device last sent a health object. Null when it never has.",
    )
    host_build: HostBuildStatus | None = Field(
        default=None, description="Build reported by this device's current heartbeat.",
    )
    tunnel_status: PortalTunnelStatus = PortalTunnelStatus.NONE
    tunnel_readiness: Literal[
        "ready", "heartbeat_missing", "heartbeat_stale", "tunnel_unallocated",
        "tunnel_revoked", "peer_pending", "ack_pending", "sync_failed", "handshake_stale",
    ] | None = Field(default=None, description="Current tunnel condition, independent of hardware shape.")
    tunnel_peer_set: bool = False
    tunnel_ack_applied: bool = False
    certified_catalog_ids: list[str] = Field(
        default_factory=list,
        description="Catalog ids this device is certified to run. Empty when none.",
    )


class PathBRun(BaseModel):
    """Host certification run. Measurements remain null until persisted."""

    model_config = ConfigDict(title="Host certification run")

    run_id: uuid.UUID
    device_id: uuid.UUID
    class_id: str
    suite_id: str | None = None
    status: JobStatus
    path_b_state: HostCertificationState
    created_at: datetime
    completed_at: datetime | None = None
    tokens_per_sec: float | None = None
    power_w: float | None = None
    thermal_c: float | None = None


class PathBDeviceRuns(BaseModel):
    """Host certification history for one device. An empty list means no runs."""

    model_config = ConfigDict(title="Host certification history")

    device_id: uuid.UUID
    class_id: str
    path_b_state: HostCertificationState
    last_path_b_at: HostCertificationTime = None
    runs: list[PathBRun]


class CertifiedHostRef(BaseModel):
    """Host chip on a renter catalog card. Device id and public label only."""

    device_id: uuid.UUID
    public_label: str


class RenterHost(BaseModel):
    """Renter chooser row. Not HostStatus. No serial, site, org, or keys."""

    device_id: uuid.UUID
    public_label: str
    class_id: str
    certified: bool
    online: bool
    sell_state: SellState
    qualified_protection_modes: list[ProtectionMode] = Field(
        default_factory=list,
        description="Independently approved modes; local reports never populate this list.",
    )
    certified_catalog_ids: list[str] = Field(
        default_factory=list,
        description="Catalog ids this host is certified to run. Empty when none.",
    )


class RenterCatalogEntry(BaseModel):
    """Signed-in catalog card. Public catalog display fields, without measured rates.

    ``certified_hosts`` stays off GET /catalog so device ids are not public.
    """

    id: str
    artifact_name: str
    class_id: str
    certified: bool
    certification_state: Literal["certified", "soak_pending", "candidate"] = "candidate"
    quant: str | None = None
    format: str | None = None
    runtime: str | None = None
    advertised_context: int | None = None
    per_1k_token_cents: int = Field(..., ge=0)
    loaded_hour_min_cents: int = Field(..., ge=0)
    image_ref: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    certified_hosts: list[CertifiedHostRef] = Field(default_factory=list)


class PublicNode(BaseModel):
    """Marketing node row. No serial, org, keys, or device_id."""

    public_label: str
    class_id: str
    certified: bool
    online: bool
    selling: bool


class DeviceCreate(BaseModel):
    class_id: str = Field(..., min_length=1, max_length=64)
    host_org_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Owning host organization. Omit to use the caller's own host "
            "organization from its membership."
        ),
    )
    serial: str = Field(..., min_length=1, max_length=128)
    path_a: PathAAttest
    usdc_pubkey: str | None = Field(default=None, max_length=64)
    site_id: str | None = Field(
        default=None,
        description="Optional Brewnix site bind. Token site_id is the enqueue scope.",
    )
    role: PlaneRole = Field(
        default=PlaneRole.HOST,
        description="Operator pin. host | gateway | plane. Default host. Enroll cannot change it.",
    )
    lab: bool = Field(
        default=False,
        description=(
            "Fyber lab box for class-envelope soaks. Campaigns target lab=true; "
            "renter enrolls stay lab=false."
        ),
    )

    @field_validator("site_id", mode="before")
    @classmethod
    def _optional_site_id(cls, value: object) -> str | None:
        return optional_site_id(value)


class HostWorkload(BaseModel):
    device_id: uuid.UUID
    host_name: str
    running: int = 0
    awaiting_start: int = 0


class CallerHostOrg(BaseModel):
    """The caller's own host organization for host write routes."""

    host_org_id: uuid.UUID | None = Field(
        default=None,
        description="Organization from the caller's host membership; null without one.",
    )
    fleet_wide: bool = Field(
        default=False,
        description="Host support, purpose=service or internal: may act on every host.",
    )


class DeviceSiteBind(BaseModel):
    """Operator bind. Device.site_id is the sole Brewnix job scope — not a second tree."""

    site_id: str | None = Field(
        default=None,
        description="Bind this box to a site_id. Empty unbinds. Not a membership table.",
    )

    @field_validator("site_id", mode="before")
    @classmethod
    def _optional_site_id(cls, value: object) -> str | None:
        return optional_site_id(value)


class Device(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    class_id: str
    host_org_id: uuid.UUID
    serial: str
    host_name: str | None = None
    archived_at: datetime | None = None
    path_a: PathAAttest
    path_b_state: HostCertificationState = PathBState.UNCERTIFIED
    sell_state: SellState = SellState.NA
    loaded_instance_state: LoadedInstanceState = LoadedInstanceState.NONE
    loaded_catalog_id: str | None = None
    enroll_token_hash: str | None = Field(default=None, exclude=True)
    enroll_token_used_hash: str | None = Field(default=None, exclude=True)
    enroll_token_prefix: str | None = None
    device_secret_hash: str | None = Field(default=None, exclude=True)
    credential_prefix: str | None = None
    enrolled: bool = False
    last_heartbeat_at: datetime | None = None
    last_path_b_at: HostCertificationTime = None
    environment_changed_at: datetime | None = None
    observed_environment_hash: str | None = None
    certified_environment_hash: str | None = None
    last_image_hash: str | None = None
    last_loaded_model_hash: str | None = None
    last_uptime_s: int | None = None
    last_thermal_c: float | None = None
    usdc_pubkey: str | None = None
    wg_public_key: str | None = None
    site_id: str | None = None
    role: PlaneRole = PlaneRole.HOST
    host_type: HostType | None = HostType.MODEL
    private_host: bool = False
    leaser_selling_hold: bool = False
    admin_selling_hold: bool = False

    @property
    def selling_held(self) -> bool:
        return self.leaser_selling_hold or self.admin_selling_hold

    owner_close_requested_at: datetime | None = None
    reboot_required: bool = False
    lab: bool = False
    hardware_shape_signature: str | None = None
    required_certification_protocol: Literal["sustained-decode-v2"] | None = None
    created_at: datetime

    def to_host_status(
        self,
        tunnel: Tunnel | None = None,
        *,
        store=None,
        certified_catalog_ids: list[str] | None = None,
        stale: bool = False,
        health_received_at: datetime | None = None,
    ) -> HostStatus:
        """Portal host status. Green / suspended / uncertified. No secrets or WG keys."""
        tunnel_status = PortalTunnelStatus.NONE
        peer_set = False
        ack_applied = False
        if tunnel is not None and tunnel.status is TunnelStatus.REVOKED:
            tunnel_status = PortalTunnelStatus.REVOKED
        elif tunnel is not None and tunnel.status is TunnelStatus.ALLOCATED:
            tunnel_status = PortalTunnelStatus.ALLOCATED
            peer_set = bool((tunnel.peer_public_key or "").strip())
            ack_applied = bool(tunnel.ack_applied)
        from hypermesh_service.recertification import certification_current

        block_category: str | None = None
        progress = None
        if store is not None:
            from hypermesh_service.certification_convergence import (
                certification_block_category, certification_progress,
            )

            now = datetime.now(UTC)
            category = certification_block_category(store, self, now=now)
            if self.observed_environment_hash is not None:
                block_category = category.value
            progress = certification_progress(store, self, category, now=now)

        return HostStatus(
            id=self.id,
            tenant_id=self.tenant_id,
            class_id=self.class_id,
            host_org_id=self.host_org_id,
            serial=self.serial,
            path_b_state=self.path_b_state,
            sell_state=(
                SellState.DRAINING if self.enrolled and owner_closure_pending(self) else self.sell_state
            ),
            reboot_required=self.reboot_required,
            lab=self.lab,
            site_id=self.site_id,
            host_name=self.host_name,
            archived_at=self.archived_at,
            enrolled=self.enrolled,
            last_heartbeat_at=self.last_heartbeat_at,
            last_path_b_at=self.last_path_b_at,
            environment_changed_at=self.environment_changed_at,
            observed_environment_hash=self.observed_environment_hash,
            certified_environment_hash=self.certified_environment_hash,
            certification_fresh=certification_current(self) if self.observed_environment_hash is not None else None,
            certification_expires_at=None,
            certification_block_category=block_category,
            certification_progress=progress,
            stale=stale,
            health_received_at=health_received_at,
            tunnel_status=tunnel_status,
            tunnel_peer_set=peer_set,
            tunnel_ack_applied=ack_applied,
            certified_catalog_ids=list(certified_catalog_ids or []),
        )

    def to_enrolled_payload(self) -> dict[str, object]:
        return {
            "device_id": str(self.id),
            "tenant_id": str(self.tenant_id),
            "class_id": self.class_id,
            "host_org_id": str(self.host_org_id),
            "serial": self.serial,
            "path_a_sku": self.path_a.sku,
            "path_a_identity": self.path_a.identity,
            "enroll_token_prefix": self.enroll_token_prefix,
            "role": self.role,
        }

    def to_deenrolled_payload(self) -> dict[str, object]:
        """Ids only. Never the raw enroll token or device secret."""

        return {
            "device_id": str(self.id),
            "tenant_id": str(self.tenant_id),
            "class_id": self.class_id,
            "serial": self.serial,
            "enrolled": False,
        }


class DeviceCreated(Device):
    """POST /devices returns the one-time enroll token once. Never persist the raw value."""

    issued_enroll_token: str | None = None


class CatalogOrigin(StrEnum):
    """How a catalog row entered the plane. Door admission only gates upload."""

    SEED = "seed"
    LAB = "lab"
    UPLOAD = "upload"


class CatalogEntry(BaseModel):
    """P2 catalog row. `certified` is on this API."""

    benchmark_revision: uuid.UUID | None = None
    benchmark_envelope: dict | None = None

    id: str
    tenant_id: uuid.UUID
    artifact_name: str
    class_id: str
    file_hash: str | None = Field(
        default=None,
        description="GGUF content sha256. Volume-mount / artifact identity.",
    )
    image_ref: str | None = Field(
        default=None,
        description=(
            "Runtime image reference (repository:tag, version or channel tag) for "
            "lease_start. Never a digest pin. Distinct from file_hash."
        ),
    )
    quant: str | None = None
    format: str | None = None
    runtime: str | None = None
    advertised_context: int | None = None
    onboarding_source_ref: str | None = None
    certified: bool = False
    tokens_per_sec: float | None = None
    per_1k_token_cents: int = Field(..., ge=0)
    loaded_hour_min_cents: int = Field(..., ge=0)
    origin: CatalogOrigin = CatalogOrigin.SEED
    admission_id: uuid.UUID | None = Field(
        default=None,
        description="AIuditor admission that promoted an upload row. Lab/seed stay null.",
    )
    size_bytes: int | None = Field(
        default=None,
        ge=0,
        le=2**63 - 1,
        description=(
            "Weight size in bytes from catalog or app intake. "
            "Not an infra config value. Null fails lab_pull closed."
        ),
    )

    def to_public_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "artifact_name": self.artifact_name,
            "class_id": self.class_id,
            "file_hash": self.file_hash,
            "image_ref": self.image_ref,
            "quant": self.quant,
            "format": self.format,
            "runtime": self.runtime,
            "advertised_context": self.advertised_context,
            "certified": self.certified,
            "tokens_per_sec": self.tokens_per_sec,
            "per_1k_token_cents": self.per_1k_token_cents,
            "loaded_hour_min_cents": self.loaded_hour_min_cents,
            "origin": self.origin.value,
            "admission_id": str(self.admission_id) if self.admission_id else None,
            "size_bytes": self.size_bytes,
        }


class CatalogStatus(CatalogEntry):
    """Read-only certification state derived from plane jobs, never persisted."""

    certification_state: Literal["certified", "soak_pending", "candidate"]


class LeaseCreate(BaseModel):
    self_use: bool = Field(default=False, strict=True, description="Request free organization self-use; verified by the server, capped at one hour.")
    request_id: uuid.UUID
    contract_meters: list[str] = Field(default_factory=lambda: ["wall_time", "capacity_block"], min_length=1, max_length=8)
    protection_policy_version: int = Field(default=1, ge=1, le=1, strict=True)
    kind: LeaseKind
    protection_requirements: list[ProtectionMode] = Field(
        default_factory=list, max_length=2,
        description="Optional required protections. All must be qualified; never downgrade. Protected placement is unavailable until verification is implemented.",
    )

    @field_validator("protection_requirements")
    @classmethod
    def _unique_protection_requirements(cls, value: list[ProtectionMode]) -> list[ProtectionMode]:
        if len(value) != len(set(value)):
            raise ValueError("duplicate protection requirement")
        return value
    @field_validator("contract_meters")
    @classmethod
    def _valid_contract_meters(cls, value):
        if any(meter not in {"wall_time", "capacity_block", "token_digest_count", "prompt_digest_count"} for meter in value):
            raise ValueError("Unknown contract meter")
        return value

    renter_user_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Optional. Tenant-session path sets renter from token sub and "
            "rejects a mismatch. Not a trusted body UUID."
        ),
    )
    class_id: str | None = Field(default=None, max_length=64)
    catalog_id: str | None = Field(default=None, max_length=64)
    device_id: uuid.UUID | None = Field(
        default=None,
        description="Required when purpose is renter. Binds that host; no auto-pick.",
    )
    reserved_hours: int = Field(default=1, ge=1, le=24 * 30)
    buyer_use: Literal["business", "personal"] | None = None
    purpose: TicketPurpose | None = None
    contract_id: uuid.UUID | None = Field(
        default=None,
        description="Signed AIuditor contract. Settling the lease payment auto-signs one when omitted.",
    )

    @field_validator("purpose", mode="before")
    @classmethod
    def _purpose_or_none(cls, value: object) -> TicketPurpose | None:
        if value is None or value == "":
            return None
        raw = str(value).strip().lower()
        aliases = {
            "named service account": TicketPurpose.SERVICE,
            "service_account": TicketPurpose.SERVICE,
            "service-account": TicketPurpose.SERVICE,
        }
        raw = aliases.get(raw, raw)
        return TicketPurpose(raw)

    @model_validator(mode="after")
    def _kind_fields(self) -> LeaseCreate:
        if self.self_use and (self.device_id is None or self.reserved_hours != 1 or self.purpose not in (None, TicketPurpose.RENTER)):
            raise ValueError("Self-use requires a selected device, renter purpose and one reserved hour")
        if self.kind is LeaseKind.P1_HARDWARE:
            if not self.class_id:
                raise ValueError("P1 leases require class_id")
            if self.catalog_id:
                raise ValueError("P1 leases do not take catalog_id")
        elif self.kind is LeaseKind.P2_LOADED_MODEL:
            if not self.catalog_id:
                raise ValueError("P2 leases require catalog_id")
            if self.class_id:
                raise ValueError("P2 leases take catalog_id, not class_id")
        else:
            _exhaustive: Never = self.kind
            raise ValueError(f"unknown lease kind {_exhaustive}")
        if self.purpose is TicketPurpose.RENTER and self.device_id is None:
            raise ValueError("renter leases require device_id")
        return self


class LeaseRenew(BaseModel):
    """Add reserved hours and reissue the ticket window. Not a new checkout."""

    reserved_hours: int = Field(default=1, ge=1, le=24 * 30)


class LeaseViolate(BaseModel):
    operation_id: uuid.UUID | None = None

    """AIuditor violation action. Internal only. Not a second payment path."""

    lease_id: uuid.UUID
    action: Literal["suspend", "stop", "refund"]
    reason: str | None = Field(default=None, max_length=120)


class AuditorTicketCreate(BaseModel):
    """Mint a purpose=ir ticket for AIuditor. Not a renter lease payment."""

    device_id: uuid.UUID
    reserved_hours: int = Field(default=24, ge=1, le=24 * 30)


class P2Usage(BaseModel):
    token_count: int = 0
    loaded_hours: int = 0


class Lease(BaseModel):
    accounting_ref: str | None = Field(default=None, max_length=128)
    accounting_quantity: dict | None = None
    accounting_reconciliation: dict | None = None
    accounting_expires_at: int | None = None
    accounting_backend: str | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def funding_state(self) -> str:
        # Additive projection: old clients continue to read status="paid".
        return "funded" if self.accounting_ref or self.status in {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE} else "unfunded"

    self_use: bool = Field(default=False, description="Organization self-use: no charge, earnings or paid reputation.")
    offer_request_sha256: str | None = Field(default=None, exclude=True)
    processing_fee_policy: dict | None = Field(default=None, exclude=True)
    protection_policy_version: int = Field(default=1, ge=1, le=1, strict=True)
    protection_requirements: list[ProtectionMode] = Field(default_factory=list, max_length=2)

    @field_validator("protection_requirements")
    @classmethod
    def _unique_protection_requirements(cls, value: list[ProtectionMode]) -> list[ProtectionMode]:
        if len(value) != len(set(value)):
            raise ValueError("duplicate protection requirements")
        return value

    private_model: dict | None = Field(default=None, exclude=True)
    id: uuid.UUID
    tenant_id: uuid.UUID
    kind: LeaseKind
    status: LeaseStatus
    renter_user_id: uuid.UUID
    renter_organization_id: uuid.UUID | None = None
    class_id: str
    catalog_id: str | None = None
    device_id: uuid.UUID | None = None
    host_org_id: uuid.UUID | None = None
    reserved_hours: int
    billing_record_id: uuid.UUID | None = None
    gross_cents: int | None = None
    payment_amount_atoms: int | None = Field(default=None, ge=0)
    payment_test_credit_available: bool = False
    creation_intent: dict | None = Field(default=None, exclude=True)
    refund_pending: dict | None = Field(default=None, exclude=True)
    payment_currency: str | None = None
    usage: P2Usage = Field(default_factory=P2Usage)
    created_at: datetime
    activated_at: datetime | None = None
    ended_at: datetime | None = None
    # Moment the host or instance check tripped. Not part of the lease document.
    failed_at: datetime | None = Field(default=None, exclude=True)
    # When a renter close was claimed. Set with the claim, in one update.
    close_requested_at: datetime | None = Field(default=None, exclude=True)
    purpose: TicketPurpose = TicketPurpose.RENTER
    contract_id: uuid.UUID | None = None
    contract_until: datetime | None = Field(default=None, exclude=True)
    # Persisted for the receipt. Excluded from the HTTP lease document.
    ruleset_version: str | None = Field(default=None, max_length=64, exclude=True)
    throughput_map_version: str | None = Field(default=None, max_length=96, exclude=True)

    def to_event_payload(self) -> dict[str, object]:
        return {
            "lease_id": str(self.id),
            "tenant_id": str(self.tenant_id),
            "kind": self.kind,
            "status": self.status,
            "class_id": self.class_id,
            "catalog_id": self.catalog_id,
            "device_id": str(self.device_id) if self.device_id else None,
            "host_org_id": str(self.host_org_id) if self.host_org_id else None,
            "renter_user_id": str(self.renter_user_id),
            "billing_record_id": str(self.billing_record_id) if self.billing_record_id else None,
            "reserved_hours": self.reserved_hours,
            "gross_cents": self.gross_cents,
            "purpose": self.purpose,
            "contract_id": str(self.contract_id) if self.contract_id else None,
        }


LEASE_AUDIT_KEYS = frozenset(
    {
        "event_id",
        "tenant_id",
        "lease_id",
        "status",
        "kind",
        "class_id",
        "catalog_id",
        "recorded_at",
        "reason",
    }
)
_LEASE_AUDIT_FORBIDDEN = ("prompt", "message", "messages", "completion", "content")


class LeaseAuditEvent(BaseModel):
    """Customer-exportable lease status change. No prompt or completion body."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    lease_id: uuid.UUID
    status: LeaseStatus
    kind: LeaseKind
    class_id: str
    catalog_id: str | None = None
    recorded_at: datetime
    reason: str | None = None

    def as_export(self) -> dict[str, str]:
        return sanitize_lease_audit_payload(
            {
                "event_id": str(self.id),
                "tenant_id": str(self.tenant_id),
                "lease_id": str(self.lease_id),
                "status": str(self.status),
                "kind": str(self.kind),
                "class_id": self.class_id,
                "catalog_id": self.catalog_id or "",
                "recorded_at": self.recorded_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "reason": self.reason or "",
            }
        )


def sanitize_lease_audit_payload(payload: dict[str, Any]) -> dict[str, str]:
    """Lock fields only. Never copy prompt or completion bodies."""

    cleaned: dict[str, str] = {}
    for key in (
        "event_id",
        "tenant_id",
        "lease_id",
        "status",
        "kind",
        "class_id",
        "catalog_id",
        "recorded_at",
        "reason",
    ):
        if key not in payload:
            continue
        cleaned[key] = str(payload[key] if payload[key] is not None else "")
    blob = str(cleaned).lower()
    if any(token in blob for token in _LEASE_AUDIT_FORBIDDEN):
        cleaned["reason"] = ""
    return cleaned


class ScorecardRecord(BaseModel):
    """One host report for one catalog row. Tok/s stay null until measured."""

    certification_fresh: bool | None = None
    certification_job_id: uuid.UUID | None = None
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")

    id: uuid.UUID
    tenant_id: uuid.UUID
    device_id: uuid.UUID
    catalog_id: str
    class_id: str
    serial: str
    image_hash: str
    runtime: str
    prompt_pack: str
    image_ref: str | None = None
    host_version: str | None = None
    source_repo: str | None = None
    source_commit: str | None = None
    source_path: str | None = None
    content_sha256: str | None = None
    sample_ms: int | None = None
    decode_tok_s: float | None = None
    sustained: bool = False
    thermal_c: float | None = None
    recorded_at: datetime

    def to_portal_dict(self) -> dict[str, object]:
        return {
            "id": str(self.id),
            "device_id": str(self.device_id),
            "catalog_id": self.catalog_id,
            "class_id": self.class_id,
            "serial": self.serial,
            "image_hash": self.image_hash,
            "runtime": self.runtime,
            "prompt_pack": self.prompt_pack,
            "image_ref": self.image_ref,
            "host_version": self.host_version,
            "sample_ms": self.sample_ms,
            "decode_tok_s": self.decode_tok_s,
            "sustained": self.sustained,
            "thermal_c": self.thermal_c,
            "recorded_at": self.recorded_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }


class ScorecardReport(BaseModel):
    measurement: Measurement | None = None
    certification_job_id: uuid.UUID | None = None
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    device_id: uuid.UUID
    catalog_id: str = Field(..., min_length=1, max_length=64)
    image_hash: str | None = Field(default=None, max_length=128)
    runtime: str | None = Field(default=None, max_length=64)
    prompt_pack: str | None = Field(default=None, max_length=64)
    image_ref: str | None = Field(default=None, max_length=256)
    sample_ms: int | None = Field(default=None, ge=0)
    decode_tok_s: float | None = Field(default=None, ge=0)
    sustained: bool = False
    thermal_c: float | None = None


class CertJob(BaseModel):
    lab_binding: dict | None = Field(default=None, exclude=True)
    certification_evidence: dict | None = Field(default=None, exclude=True)
    certification_policy: dict | None = Field(default=None, exclude=True)
    sandbox_result: dict | None = Field(default=None, exclude=True)
    result_effects_completed_at: datetime | None = None
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    id: uuid.UUID
    tenant_id: uuid.UUID
    device_id: uuid.UUID
    suite_id: str | None = None
    kind: JobKind
    status: JobStatus = JobStatus.PENDING
    created_at: datetime
    completed_at: datetime | None = None
    image_hash: str | None = None
    lease_id: uuid.UUID | None = None
    catalog_id: str | None = None
    image_ref: str | None = None
    # Trusted fetch pin for lab_pull (repo@rev/file). Not an OCI digest.
    source_ref: str | None = None
    file_hash: str | None = None
    size_bytes: int | None = Field(default=None, ge=0, le=2**63-1)
    runtime: str | None = None
    ticket: str | None = None
    until: datetime | None = None
    sell_state: SellState | None = None
    dispatch_skip_reason: str | None = Field(
        default=None,
        max_length=256,
        description=(
            "Why dispatch left this job pending. Set on a lab_pull the disk "
            "gate held, and on a cert job for the same catalog held with it. "
            "Cleared when the job is handed to the host. Not a secret."
        ),
    )

    def to_event_payload(self) -> dict[str, object]:
        if self.kind not in EventJobKindV1:
            raise ValueError(f"{self.kind!r} is not a valid {EventJobKindV1.__name__}")
        return {
            "job_id": str(self.id),
            "tenant_id": str(self.tenant_id),
            "device_id": str(self.device_id),
            "suite_id": self.suite_id,
            "kind": self.kind,
            "status": self.status,
            "image_hash": self.image_hash,
            "lease_id": str(self.lease_id) if self.lease_id else None,
            "sell_state": self.sell_state,
        }

    def to_agent_job(self) -> AgentJob:
        from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS

        protocol = (self.lab_binding or {}).get("measurement_protocol")
        return AgentJob(
            measurement_protocol=protocol,
            report_runtime_identity=protocol in SUSTAINED_PROTOCOLS,
            environment_hash=self.environment_hash,
            job_id=self.id,
            kind=self.kind,
            device_id=self.device_id,
            lease_id=self.lease_id,
            catalog_id=self.catalog_id,
            image_ref=None if self.kind is JobKind.LAB_PULL else self.image_ref,
            source_ref=self.source_ref,
            file_hash=self.file_hash,
            size_bytes=self.size_bytes,
            runtime=self.runtime,
            suite_id=self.suite_id,
            ticket=self.ticket,
            until=self.until,
        )


class CertJobEventV1(CertJob):
    """Owner projection of the frozen certification serializer, never eviction."""
    kind: EventJobKindV1


class AgentEnrollRequest(BaseModel):
    host_name: str | None = Field(default=None, min_length=1, max_length=128)
    wg_public_key: str | None = Field(default=None, min_length=44, max_length=44)

    enroll_token: str = Field(..., min_length=8, max_length=256)
    image_hash: str | None = Field(default=None, max_length=128)
    host_type: HostType | None = Field(
        default=None,
        description="model or supervisor. Omitted leaves the stored type (model on a new row).",
    )
    role: PlaneRole | None = Field(
        default=None,
        description=(
            "Optional echo of the mint pin. Ignored when omitted. "
            "If sent, must match the enroll-token pin or 422."
        ),
    )


class AgentEnrollResponse(BaseModel):
    device_id: uuid.UUID
    credential_prefix: str
    device_secret: str
    role: PlaneRole = PlaneRole.HOST


class EnrollTokenRequest(BaseModel):
    """Operator pin. Binary on disk is not the role.

    Omit / null / missing ``role`` leaves the existing device pin. Only an
    explicit ``role`` field changes it. Empty JSON ``{}`` is not a host reset.
    """

    role: PlaneRole | None = None


class EnrollTokenResponse(BaseModel):
    enroll_token: str
    role: PlaneRole = PlaneRole.HOST


_TUNNEL_STATE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ERROR_CLASS = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,63}$")
_HEX_COMMIT = re.compile(r"^[0-9a-fA-F]{1,64}$")
_INT32_MAX = 2_147_483_647


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class AgentHealth(BaseModel):
    reboot_required: StrictBool | None = None
    post_reboot_ready: StrictBool | None = None
    certification_protocols: list[Literal["sustained-decode-v2"]] | None = Field(default=None, max_length=1)
    certification_series_v3: bool = False
    """Optional heartbeat health. All fields optional. No secrets.

    Field names are a fixed additive contract. Unknown names are ignored.
    """

    tunnel_state: str | None = None
    last_sync_at: datetime | None = None
    last_sync_error_class: str | None = None
    last_sync_http_status: int | None = Field(default=None, ge=0, le=599)
    handshake_age_s: int | None = Field(default=None, ge=0, le=_INT32_MAX)
    wg_pid: int | None = Field(default=None, ge=0, le=_INT32_MAX)
    wg_port: int | None = Field(default=None, ge=1, le=65535)
    lease_container_count: int | None = Field(default=None, ge=0, le=_INT32_MAX)
    build_version: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9.+_-]+$")
    build_number: int | None = Field(default=None, ge=0, le=2**63-1)
    build_channel: Literal["test", "prod", ""] | None = None
    build_commit: str | None = None
    model_cache_hashes: list[Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$", max_length=71)]] | None = Field(default=None, max_length=1024)
    model_cache_available_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    disk_free_bytes: int | None = Field(
        default=None,
        ge=0,
        le=2**63 - 1,
        description=(
            "Free bytes available to non-root users on the model path's "
            "filesystem. Omitted when it cannot be resolved."
        ),
    )
    model_cache_evictable_bytes: int | None = Field(
        default=None,
        ge=0,
        le=2**63 - 1,
        description=(
            "Bytes the host can free by evicting least-recently-used models "
            "before a pull. Send this only when the host performs that "
            "eviction before its download preflight. Measure it on the same "
            "filesystem as disk_free_bytes, and never count the loaded or "
            "leased model (LRU rule decided 2026-09-26). The host-side change "
            "is hypermesh-host's LRU pull request. Omit the field when the "
            "host does not evict."
        ),
    )
    host_type: HostType | None = None

    @field_validator(
        "tunnel_state", "last_sync_error_class", "build_commit", mode="before"
    )
    @classmethod
    def _empty_string_is_absent(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("tunnel_state")
    @classmethod
    def _short_tunnel_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip().lower()
        if _TUNNEL_STATE.fullmatch(token) is None:
            raise ValueError("tunnel_state must be a short token")
        return token

    @field_validator("last_sync_error_class")
    @classmethod
    def _short_error_class(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip()
        if _ERROR_CLASS.fullmatch(token) is None:
            raise ValueError("last_sync_error_class must be a short class name")
        return token

    @field_validator("build_commit")
    @classmethod
    def _hex_build_commit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip().lower()
        if _HEX_COMMIT.fullmatch(token) is None:
            raise ValueError("build_commit must be a hex string of at most 64 characters")
        return token


class AgentHeartbeatRequest(BaseModel):
    hardware_shape: CertificationShape | None = None
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    host_name: str | None = Field(default=None, min_length=1, max_length=128)
    device_id: uuid.UUID
    image_hash: str | None = Field(default=None, max_length=128)
    loaded_model_hash: str | None = Field(default=None, max_length=128)
    uptime_s: int | None = Field(default=None, ge=0)
    thermal_c: float | None = None
    sell_state: SellState | None = None
    health: AgentHealth | None = None


class AgentHeartbeatResponse(BaseModel):
    reboot_certification_current: bool = False
    native_certification_due: bool = False
    hardware_shape_signature: str | None = None
    hardware_shape_approved: bool | None = None
    device_id: uuid.UUID
    path_b_state: HostCertificationState
    sell_state: SellState = SellState.NA
    accepted_at: datetime
    certification_block_category: str | None = None
    certification_progress: CertificationProgress | None = None

    @computed_field
    @property
    def certification_state(self) -> PathBState:
        """Host certification status, with the legacy field retained for older agents."""
        return self.path_b_state


class FleetAlertKind(StrEnum):
    HEARTBEAT_STALE = "heartbeat_stale"
    HANDSHAKE_STALE = "handshake_stale"
    TUNNEL_SYNC_FAILING = "tunnel_sync_failing"
    BUILD_DRIFT = "build_drift"


class FleetAlertState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class DeviceHealth(BaseModel):
    certification_protocols: list[Literal["sustained-decode-v2"]] | None = Field(default=None, max_length=1)
    """One health row per device. Written only by that device's heartbeat."""

    device_id: uuid.UUID
    tenant_id: uuid.UUID
    tunnel_state: str | None = None
    last_sync_at: datetime | None = None
    last_sync_error_class: str | None = None
    last_sync_http_status: int | None = None
    handshake_age_s: int | None = None
    wg_pid: int | None = None
    wg_port: int | None = None
    lease_container_count: int | None = None
    build_version: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9.+_-]+$")
    build_number: int | None = Field(default=None, ge=0, le=2**63-1)
    build_channel: Literal["test", "prod", ""] | None = None
    build_commit: str | None = None
    model_cache_hashes: list[Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$", max_length=71)]] | None = Field(default=None, max_length=1024)
    model_cache_available_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    disk_free_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    model_cache_evictable_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    received_at: datetime
    sync_error_since: datetime | None = None


class FleetHealthConfig(BaseModel):
    """Per-tenant fleet windows. Thresholds live here, not in the environment.

    expected_build_commit is null until the deploy path sets it.
    """

    tenant_id: uuid.UUID
    heartbeat_stale_s: int = Field(default=180, ge=1)
    handshake_stale_s: int = Field(default=300, ge=1)
    sync_fail_s: int = Field(default=300, ge=1)
    expected_build_commit: str | None = None


class ExpectedBuildCommitUpdate(BaseModel):
    """Deploy path body. Empty clears the expected commit."""

    expected_build_commit: str | None = None

    @field_validator("expected_build_commit", mode="before")
    @classmethod
    def _empty_clears(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("expected_build_commit")
    @classmethod
    def _hex_or_absent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip().lower()
        if _HEX_COMMIT.fullmatch(token) is None:
            raise ValueError("expected_build_commit must be a hex string of at most 64 characters")
        return token


class FleetAlert(BaseModel):
    """One open or resolved fleet alert. detail is a short non-secret note."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    device_id: uuid.UUID
    kind: FleetAlertKind
    state: FleetAlertState
    first_seen: datetime
    last_seen: datetime
    resolved_at: datetime | None = None
    detail: str | None = Field(default=None, max_length=256)


class HostUpdateStatus(BaseModel):
    channel: Literal["test", "prod"]
    installed_build: int
    latest_build: int
    update_due_at: datetime | None = None
    update_overdue: bool


class DeviceHealthView(BaseModel):
    """Ops read row. Health fields plus staleness. No secrets."""

    device_id: uuid.UUID
    host_org_id: uuid.UUID
    stale: bool
    last_heartbeat_at: datetime | None = None
    received_at: datetime | None = None
    tunnel_state: str | None = None
    last_sync_at: datetime | None = None
    last_sync_error_class: str | None = None
    last_sync_http_status: int | None = None
    handshake_age_s: int | None = None
    wg_pid: int | None = None
    wg_port: int | None = None
    lease_container_count: int | None = None
    build_commit: str | None = None
    disk_free_bytes: int | None = None
    model_cache_evictable_bytes: int | None = None
    host_update: HostUpdateStatus | None = None
    held_pull_count: int = 0
    held_pull_reason: str | None = None


class FleetHealthReport(BaseModel):
    devices: list[DeviceHealthView]
    alerts: list[FleetAlert]


class AgentJob(BaseModel):
    benchmark: dict | None = None
    measurement_protocol: str | None = None
    report_runtime_identity: bool = False
    trusted_meter: dict | None = None
    certification_context_tokens: int | None = Field(default=None, ge=512, le=131072)
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    model_configuration: dict | None = None
    model_configuration_sha256: str | None = None
    # Additive workload identity, distinct from the runtime image reference.
    file_hash: str | None = None
    size_bytes: int | None = None
    backend: str | None = None
    job_id: uuid.UUID
    kind: JobKind
    device_id: uuid.UUID
    lease_id: uuid.UUID | None = None
    catalog_id: str | None = None
    image_ref: str | None = None
    source_ref: str | None = None
    runtime: str | None = None
    suite_id: str | None = None
    ticket: str | None = None
    until: datetime | None = None


    @field_validator("image_ref")
    @classmethod
    def channel_reference(cls, value):
        return runtime_image(value) if value else value


class JobCreate(BaseModel):
    """Operator / portal enqueue. lease_stop and lease_start require lease_id."""

    device_id: uuid.UUID
    kind: JobKind = JobKind.PATH_B
    suite_id: str = Field(default=THIN_SUITE_ID, max_length=64)
    until: datetime | None = None
    lease_id: uuid.UUID | None = None
    resume: bool = Field(
        default=False,
        description=(
            "With kind sell_pause: resume selling. The plane sets until to its "
            "current time and the Host treats a pause that has ended as a resume. "
            "Do not send until with resume."
        ),
    )

    @field_validator("lease_id", mode="before")
    @classmethod
    def _empty_lease_id(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @model_validator(mode="after")
    def _lease_jobs_need_lease_id(self) -> JobCreate:
        if self.kind in {JobKind.LEASE_STOP, JobKind.LEASE_START} and self.lease_id is None:
            raise ValueError(f"{self.kind.value} requires lease_id")
        if self.resume and (self.kind is not JobKind.SELL_PAUSE or self.until is not None):
            raise ValueError("resume is only valid with kind sell_pause and no until")
        return self


class LabSoakCreate(BaseModel):
    """Control-plane lab soak queue. Picks one ready lab host for the class."""

    class_id: str = Field(..., min_length=1, max_length=64)
    catalog_id: str = Field(..., min_length=1, max_length=64)
    artifact_name: str | None = Field(default=None, max_length=120)
    file_hash: str | None = Field(default=None, max_length=256)
    quant: str | None = Field(default=None, max_length=32)
    runtime: str | None = Field(default="nvidia", max_length=64)
    source_ref: str | None = Field(
        default=None,
        max_length=512,
        description="Metadata pin for lab_pull (repo@rev/file). Not an OCI digest.",
    )
    enqueue_pull: bool = True
    size_bytes: int | None = Field(
        default=None,
        ge=0,
        le=2**63 - 1,
        description="Weight size in bytes from app intake. Stored on the catalog row.",
    )
    admission_id: uuid.UUID | None = Field(
        default=None,
        description="Tester-upload quarantine soak. Crawl/lab packs leave null.",
    )


class LabSoakQueued(BaseModel):
    lab_assignment: dict | None = None
    device_id: uuid.UUID
    class_id: str
    catalog_id: str
    soak_job_id: uuid.UUID
    pull_job_id: uuid.UUID | None = None


class CatalogPromote(BaseModel):
    """AIuditor admission allow → class-scoped catalog row. Still uncertified."""

    catalog_id: str = Field(..., min_length=1, max_length=64)
    class_id: str = Field(..., min_length=1, max_length=64)
    artifact_name: str = Field(..., min_length=1, max_length=120)
    file_hash: str = Field(..., min_length=1, max_length=256)
    format: str | None = Field(default="gguf", max_length=32)
    quant: str | None = Field(default=None, max_length=32)
    runtime: str | None = Field(default=None, max_length=64)
    admission_id: uuid.UUID
    per_1k_token_cents: int = Field(default=15, ge=0)
    loaded_hour_min_cents: int = Field(default=400, ge=0)


class JobResultBody(BaseModel):
    unbenchable_reason: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,95}$")
    environment_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    passed: bool
    image_hash: str | None = Field(default=None, max_length=128)
    sell_state: SellState | None = None
    until: datetime | None = None
    device_id: uuid.UUID | None = None
    egress_ok: bool | None = Field(
        default=None,
        description=(
            "Host egress observation for lab quarantine soaks. Explicit True "
            "required for admission sandbox pass; omitted fails closed."
        ),
    )
    egress_reason: str | None = Field(default=None, max_length=64, pattern=r"^[a-z0-9_]+$")

class Tunnel(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    lease_id: uuid.UUID | None
    device_id: uuid.UUID
    status: TunnelStatus
    endpoint: str
    server_public_key: str
    server_private_key: str | None = Field(default=None, exclude=True)
    peer_public_key: str | None = None
    peer_private_key: str | None = Field(default=None, exclude=True)
    allowed_ips: str
    client_address: str
    ack_applied: bool = False
    assigned_gateway_id: uuid.UUID | None = None
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    revoke_reason: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _discard_legacy_private_keys(cls, value):
        if isinstance(value, dict):
            value = {**value, "server_private_key": None, "peer_private_key": None}
        return value

    def to_agent_response(self) -> AgentTunnelResponse:
        return AgentTunnelResponse(
            tunnel_id=self.id,
            lease_id=self.lease_id,
            status=self.status,
            endpoint=self.endpoint,
            server_public_key=self.server_public_key,
            peer_public_key=self.peer_public_key,
            allowed_ips=self.allowed_ips,
            client_address=self.client_address,
        )

    def to_gateway_response(self) -> GatewayTunnelResponse:
        return GatewayTunnelResponse(
            tunnel_id=self.id,
            lease_id=self.lease_id,
            status=self.status,
            endpoint=self.endpoint,
            server_public_key=self.server_public_key,
            peer_public_key=self.peer_public_key,
            allowed_ips=self.allowed_ips,
            client_address=self.client_address,
            assigned_gateway_id=self.assigned_gateway_id,
        )


class AgentTunnelResponse(BaseModel):
    tunnel_id: uuid.UUID
    lease_id: uuid.UUID | None
    status: TunnelStatus
    endpoint: str
    server_public_key: str
    peer_public_key: str | None = None
    allowed_ips: str
    client_address: str


PEER_PUBLIC_KEY_NOT_REGISTERED = "peer_public_key_not_registered"
PEER_PUBLIC_KEY_NOT_REGISTERED_DETAIL = (
    "No host WireGuard public key is registered for this allocated tunnel. "
    "POST the public key to /api/v1/hypermesh/agent/tunnel/peer first."
)


class TunnelSyncError(BaseModel):
    """Allocated sync with no host public key.

    Same fields as spanopticon_models.http_common.ApiErrorBody: human
    ``detail`` and a stable machine-readable ``code``. The plane does not
    mint or return a host private key.
    """

    detail: str
    code: Literal["peer_public_key_not_registered"]


class TunnelPeerPropose(BaseModel):
    """Host-generated WireGuard public key. The private key never leaves the box."""

    peer_public_key: str = Field(..., min_length=32, max_length=64)


class GatewayTunnelResponse(BaseModel):
    """Gateway view for the Fyber gateway. Host GET shape is unchanged and separate."""

    tunnel_id: uuid.UUID
    lease_id: uuid.UUID | None
    status: TunnelStatus
    endpoint: str
    server_public_key: str
    peer_public_key: str | None = None
    allowed_ips: str
    client_address: str
    assigned_gateway_id: uuid.UUID | None = None


class RouterMetricsBody(BaseModel):
    id: uuid.UUID | None = None
    tunnel_id: uuid.UUID | None = None
    lease_id: uuid.UUID | None = None
    bytes_in: int = Field(default=0, ge=0)
    bytes_out: int = Field(default=0, ge=0)
    handshake_count: int = Field(default=0, ge=0)


class GatewayMetric(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    gateway_id: uuid.UUID
    tunnel_id: uuid.UUID | None = None
    lease_id: uuid.UUID | None = None
    bytes_in: int = 0
    bytes_out: int = 0
    handshake_count: int = 0
    recorded_at: datetime


class RouterKeyPropose(BaseModel):
    """Gateway-proposed keys. Spanopticon records them; it remains the assigner."""

    tunnel_id: uuid.UUID
    server_public_key: str = Field(..., min_length=16, max_length=128)
    server_private_key: None = None

    @field_validator("server_public_key")
    @classmethod
    def _public_only(cls, value):
        return GatewayPublicKey(public_key=value).public_key


class TunnelAckBody(BaseModel):
    applied: bool


class GatewayPublicKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_key: str

    @field_validator("public_key")
    @classmethod
    def _valid_key(cls, value):
        import base64
        try:
            raw = base64.b64decode(value, validate=True)
            if len(raw) != 32 or raw == bytes(32):
                raise ValueError()
        except ValueError:
            raise ValueError("A valid WireGuard public key is required") from None
        return value


class GatewayRecord(BaseModel):
    """Fyber gateway identity. POST/GET live under /internal. GET never returns hm_gw_."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    secret_hash: str | None = Field(default=None, exclude=True)
    credential_prefix: str | None = None
    wg_public_key: str | None = None
    role: PlaneRole = PlaneRole.GATEWAY
    created_at: datetime


class GatewayIssued(BaseModel):
    id: uuid.UUID
    name: str
    credential_prefix: str
    service_secret: str
    role: PlaneRole = PlaneRole.GATEWAY


SITE_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{1,127}$")


def normalize_site_id(value: str) -> str:
    raw = str(value).strip().lower()
    if not SITE_ID_RE.fullmatch(raw):
        raise ValueError(
            "site_id must be a lowercase identifier (letter, then [a-z0-9._-])"
        )
    return raw


def optional_site_id(value: object) -> str | None:
    if value is None or value == "":
        return None
    return normalize_site_id(str(value))


class SiteMachineToken(BaseModel):
    """Hashed Spanopticon machine/site token. Plaintext is shown once at mint."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    site_id: str
    secret_hash: str | None = Field(default=None, exclude=True)
    credential_prefix: str | None = None
    name: str | None = None
    created_by_sub: str | None = None
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    def is_live(self, now: datetime | None = None) -> bool:
        clock = now if now is not None else datetime.now(UTC)
        if clock.tzinfo is None:
            clock = clock.replace(tzinfo=UTC)
        if self.revoked_at is not None:
            return False
        if self.expires_at is None:
            return True
        exp = self.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        return clock < exp

    def to_public(self) -> SiteMachineTokenPublic:
        return SiteMachineTokenPublic(
            id=self.id,
            tenant_id=self.tenant_id,
            site_id=self.site_id,
            credential_prefix=self.credential_prefix,
            name=self.name,
            created_at=self.created_at,
            expires_at=self.expires_at,
            revoked_at=self.revoked_at,
        )


class SiteMachineTokenCreate(BaseModel):
    """Operator mint. site_id is the sole later scope (fyber.auditor v0)."""

    site_id: str = Field(..., min_length=2, max_length=128)
    name: str | None = Field(default=None, max_length=256)
    expires_in_seconds: int | None = Field(default=None, ge=60, le=31_536_000)

    @field_validator("site_id")
    @classmethod
    def _normalize_site_id(cls, value: str) -> str:
        return normalize_site_id(value)


class SiteMachineTokenPublic(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    site_id: str
    credential_prefix: str | None = None
    name: str | None = None
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


class SiteMachineTokenIssued(SiteMachineTokenPublic):
    token: str = Field(
        ...,
        description=(
            "Authorization: Bearer <spanopticon-machine-site-token>. "
            "Shown once. Store securely. Never a host, gateway, or renter key."
        ),
    )


class Site(BaseModel):
    """One site_id in a tenant and the host organization that owns it.

    owner_org is None when no single organization could be determined; only
    host support can mint tokens for such a site until an owner is assigned.
    """

    tenant_id: uuid.UUID
    site_id: str
    owner_org: uuid.UUID | None = None
    created_at: datetime


class SiteView(BaseModel):
    site_id: str
    owner_org: uuid.UUID | None = None
    created_at: datetime | None = None
    bound_device_orgs: list[uuid.UUID] = Field(
        default_factory=list,
        description="Distinct organizations of the active devices bound to this site.",
    )


class SiteOwnerAssign(BaseModel):
    owner_org: uuid.UUID


class SiteMachinePrincipal(BaseModel):
    """Verified site machine token. site_id is the sole scope."""

    site_id: str
    token_id: uuid.UUID
    tenant_id: uuid.UUID
    credential_prefix: str | None = None


class IssuedTicket(BaseModel):
    """Broker-held grant. The signed blob is the ticket; this is not a WG key."""

    lease_id: uuid.UUID
    device_id: uuid.UUID
    assigned_gateway_id: uuid.UUID
    client_address: str
    status: Literal["active"] = "active"
    exp: datetime
    ticket: str
    purpose: TicketPurpose = TicketPurpose.RENTER


class GatewayTicketRow(BaseModel):
    delegated_tenant_id: uuid.UUID | None = None
    delegated_key_fingerprints: list[str] = Field(default_factory=list)
    digest_meters: list[Literal["token_digest_count", "prompt_digest_count"]] = Field(default_factory=list)
    renter_organization_id: uuid.UUID | None = None
    lease_id: uuid.UUID
    device_id: uuid.UUID
    assigned_gateway_id: uuid.UUID
    client_address: str
    status: Literal["active"] = "active"
    exp: datetime
    ticket: str
    path_b_state: HostCertificationState = PathBState.UNCERTIFIED
    purpose: TicketPurpose = TicketPurpose.RENTER
    catalog_id: str | None = None
    catalog_origin: CatalogOrigin | None = None
    catalog_admitted: bool = False
    activated_at: datetime | None = None


class OrganizationKeyEntry(BaseModel):
    """Discovery only. Gateway must validate and enforce organization scope."""

    tenant_id: uuid.UUID
    organization_id: uuid.UUID
    fingerprint: str
    kind: Literal["renter", "ir"]


class GatewayTicketPull(BaseModel):
    """Sibling of GET /gateway/tunnels. hm_gw_ HTTPS pull; no WebSocket, no Service Bus."""

    tickets: list[GatewayTicketRow]
    revoked_lease_ids: list[uuid.UUID]
    organization_keys: list[OrganizationKeyEntry] = Field(default_factory=list)
    key_fingerprints: list[str] = Field(default_factory=list)
    ir_key_fingerprints: list[str] = Field(default_factory=list)
    revoked_key_fingerprints: list[str] = Field(default_factory=list)


class HostTicketPresence(BaseModel):
    """A lease whose gateway ticket is already issued. No ticket blob and no host address."""

    lease_id: uuid.UUID
    device_id: uuid.UUID
    ticket_present: bool = True


class HostTicketPresenceList(BaseModel):
    hosts: list[HostTicketPresence]


class RenterKeyIndexEntry(BaseModel):
    """Fingerprint the plane has published, and the tenant that owns the key.

    Keys are tenant-owned. ``kind`` is renter or ir so the door can file the
    fingerprint in the matching set. There is no lease id on this row.
    """

    fingerprint: str
    tenant_id: uuid.UUID
    kind: Literal["renter", "ir"] = "renter"


class RenterKeyIndex(BaseModel):
    organization_keys: list[OrganizationKeyEntry] = Field(default_factory=list)
    keys: list[RenterKeyIndexEntry] = Field(default_factory=list)


class MappedLeaseView(BaseModel):
    """Lease a tenant key would hit with no model override. Null when none is active."""

    lease_id: uuid.UUID | None = None
    catalog_id: str | None = None


class RenterKeyFingerprintIn(BaseModel):
    """sha256 hex of prefix.secret. The plane never stores the raw key."""

    fingerprint: str = Field(..., min_length=64, max_length=64, pattern=r"^[a-fA-F0-9]{64}$")


class ChatCompletionRequest(BaseModel):
    lease_id: uuid.UUID
    model: str | None = Field(default=None, max_length=128)
    messages: list[dict[str, Any]] = Field(default_factory=list)


class ChatCompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    model: str
    choices: list[dict[str, Any]]


DEVICE_SECRET_HEAD = "hm_dev_"
GATEWAY_SECRET_HEAD = "hm_gw_"
SITE_TOKEN_HEAD = "hm_site_"
LEASE_START_RUNTIME = "nvidia"
WG_OVERLAY_NET = "10.77.0.0/24"
WG_GATEWAY_ADDRESS = "10.77.0.1/24"
DEFAULT_WG_ENDPOINT = "wg.test.hyperme.sh:51820"
LAB_TUNNEL_ENDPOINT = DEFAULT_WG_ENDPOINT
LAB_TUNNEL_ALLOWED_IPS = WG_OVERLAY_NET
LAB_TUNNEL_CLIENT_ADDRESS = "10.77.0.2/32"
FYBER_GATEWAY_NAME = "fyber-test-gateway"
P1_NO_BOX = "no box available"
P2_NOTHING_CERTIFIED = "nothing certified to run this"
INSTANCE_NOT_READY = "instance not ready"


def hash_enroll_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def token_prefix(raw: str) -> str:
    return raw[:8]


def new_enroll_token() -> str:
    return secrets.token_urlsafe(24)


def token_matches(raw: str, stored_hash: str) -> bool:
    digest = hash_enroll_token(raw)
    return hmac.compare_digest(digest, stored_hash)


def new_device_secret() -> str:
    return DEVICE_SECRET_HEAD + secrets.token_urlsafe(24)


def device_secret_prefix(raw: str) -> str:
    rest = raw.removeprefix(DEVICE_SECRET_HEAD) if raw.startswith(DEVICE_SECRET_HEAD) else raw
    return rest[:8]


def hash_device_secret(raw: str) -> str:
    return hash_enroll_token(raw)


def device_secret_matches(raw: str, stored_hash: str) -> bool:
    return token_matches(raw, stored_hash)


def new_gateway_secret() -> str:
    return GATEWAY_SECRET_HEAD + secrets.token_urlsafe(24)


def gateway_secret_prefix(raw: str) -> str:
    rest = raw.removeprefix(GATEWAY_SECRET_HEAD) if raw.startswith(GATEWAY_SECRET_HEAD) else raw
    return rest[:8]


def hash_gateway_secret(raw: str) -> str:
    return hash_enroll_token(raw)


def gateway_secret_matches(raw: str, stored_hash: str) -> bool:
    return token_matches(raw, stored_hash)


def new_site_machine_token() -> str:
    return SITE_TOKEN_HEAD + secrets.token_urlsafe(24)


def site_token_prefix(raw: str) -> str:
    rest = raw.removeprefix(SITE_TOKEN_HEAD) if raw.startswith(SITE_TOKEN_HEAD) else raw
    return rest[:8]


def hash_site_token(raw: str) -> str:
    return hash_enroll_token(raw)


def site_token_matches(raw: str, stored_hash: str) -> bool:
    return token_matches(raw, stored_hash)


def looks_like_site_machine_token(raw: str) -> bool:
    return raw.startswith(SITE_TOKEN_HEAD) and len(raw) > len(SITE_TOKEN_HEAD)


_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_LOTTERY_SEED = re.compile(r"^[0-9a-f]{1,128}$")


def pricing_pool_id(class_id: str, region: str = "default") -> str:
    """Canonical pool id. Region is ``default`` until a second region exists."""

    return f"{class_id}@{region}"


class PricingPoolKind(StrEnum):
    P1 = "P1"
    P2 = "P2"


class PricingRoundType(StrEnum):
    REALTIME = "realtime"
    DAY_AHEAD = "day_ahead"


class PricingOrderStatus(StrEnum):
    OPEN = "open"
    FILLED = "filled"
    PARTIAL = "partial"
    UNFILLED = "unfilled"
    CANCELLED = "cancelled"


class PricingAlertKind(StrEnum):
    DEGRADED_ROUNDS = "degraded_rounds"
    ENGINE_UNREACHABLE = "engine_unreachable"


class PricingAlertState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class DuplicatePricingRoundError(ValueError):
    """round_id is already stored. A cleared round is not priced again."""

    def __init__(self, round_id: str) -> None:
        self.round_id = round_id
        super().__init__(f"pricing round_id already stored: {round_id}")


class PricingRung(BaseModel):
    """One step of the max-price ladder."""

    pool_id: str
    max_cents: int = Field(ge=0)
    willingness_cents: int | None = Field(default=None, ge=0)
    notify_cents: int | None = Field(default=None, ge=0)
    confirm_cents: int | None = Field(default=None, ge=0)
    auto_fallback_cents: int | None = Field(default=None, ge=0)
    stop_cents: int | None = Field(default=None, ge=0)


class PricingPain(BaseModel):
    fallen_back: dict[str, bool] = Field(default_factory=dict)
    confirmed: bool = False
    notify_count: int = Field(default=0, ge=0)


class PricingBoost(BaseModel):
    applied: str = "1"
    direction: int = Field(default=0)
    prev_trail: str | None = None

    @field_validator("direction")
    @classmethod
    def _direction(cls, value: int) -> int:
        if value not in (-1, 0, 1):
            raise ValueError("boost direction must be -1, 0, or 1")
        return value


class PricingSupplyTier(BaseModel):
    reserve_cents: int = Field(ge=0)
    hours: Decimal


class PricingPool(BaseModel):
    pool_id: str = Field(min_length=3, max_length=129)
    tenant_id: uuid.UUID
    class_id: str = Field(min_length=1, max_length=64)
    region: str = Field(default="default", min_length=1, max_length=64)
    kind: PricingPoolKind
    created_at: datetime

    @model_validator(mode="after")
    def _id_matches_class_and_region(self) -> PricingPool:
        expected = pricing_pool_id(self.class_id, self.region)
        if self.pool_id != expected:
            raise ValueError(f"pool_id must be {expected}")
        return self


class PricingRound(BaseModel):
    round_id: str = Field(min_length=1, max_length=128)
    tenant_id: uuid.UUID
    round_start: datetime
    round_type: PricingRoundType
    ruleset_version: str = Field(min_length=1, max_length=64)
    engine_version: str = Field(min_length=1, max_length=32)
    degraded: bool
    request_hash: str
    idempotency_key: str = Field(min_length=1, max_length=128)
    lottery_seed_commit: str
    lottery_seed: str | None = None
    created_at: datetime

    @field_validator("request_hash", "lottery_seed_commit")
    @classmethod
    def _sha256(cls, value: str) -> str:
        token = value.strip().lower()
        if _SHA256_HEX.fullmatch(token) is None:
            raise ValueError("expected sha256 hex")
        return token

    @field_validator("lottery_seed")
    @classmethod
    def _seed(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip().lower()
        if _LOTTERY_SEED.fullmatch(token) is None:
            raise ValueError("lottery_seed must be hex")
        return token


class PricingPoolPrice(BaseModel):
    """One pool's clearing row. trailing_state is the memory the next round sends."""

    round_id: str = Field(min_length=1, max_length=128)
    pool_id: str = Field(min_length=3, max_length=129)
    tenant_id: uuid.UUID
    base_cents: int = Field(ge=0)
    next_base_cents: int = Field(ge=0)
    floor_cents: int | None = Field(default=None, ge=0)
    reserve_cents: int = Field(ge=0)
    cap_cents: int = Field(ge=0)
    utilization: Decimal
    demand_hours: Decimal
    supply_hours: Decimal
    supply_clamped: bool
    reserve_source: str = Field(min_length=1, max_length=64)
    rationed: bool
    boost_active: bool
    boost_multiple: Decimal
    at_cap: bool
    at_floor: bool
    scarce: bool
    org_cap_applied: bool
    degraded: bool
    ruleset_version: str = Field(min_length=1, max_length=64)
    boost: PricingBoost
    next_ema_cents: int = Field(ge=0)
    trailing_state: dict[str, Any] = Field(default_factory=dict)
    supply_tiers: list[PricingSupplyTier] | None = None


class PricingOrder(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    tenant_id: uuid.UUID
    org_id: str = Field(min_length=1, max_length=128)
    pool_id: str = Field(min_length=3, max_length=129)
    rungs: list[PricingRung] = Field(min_length=1)
    tip_cents: int = Field(default=0, ge=0)
    hours: Decimal
    pain: PricingPain | None = None
    status: PricingOrderStatus
    prepay_ref: str | None = Field(default=None, max_length=255)
    created_at: datetime

    @model_validator(mode="after")
    def _hours_positive(self) -> PricingOrder:
        if self.hours <= 0:
            raise ValueError("hours must be positive")
        return self


class PricingFill(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    round_id: str = Field(min_length=1, max_length=128)
    order_id: str = Field(min_length=1, max_length=128)
    pool_id: str = Field(min_length=3, max_length=129)
    org_id: str = Field(min_length=1, max_length=128)
    rung_index: int = Field(ge=0)
    hours: Decimal
    device_id: uuid.UUID | None = None
    lease_id: uuid.UUID | None = None
    pay_cents: int = Field(ge=0)
    total_cents: int = Field(ge=0)
    tip_cents: int = Field(ge=0)
    lock_until: datetime
    ruleset_version: str = Field(min_length=1, max_length=64)
    engine_version: str = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _hours_positive(self) -> PricingFill:
        if self.hours <= 0:
            raise ValueError("hours must be positive")
        return self


class PricingCostInput(BaseModel):
    """Floor inputs for one device or one class. Processor fields feed token prices."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    device_id: uuid.UUID | None = None
    class_id: str | None = Field(default=None, max_length=64)
    capex_cents: int = Field(ge=0)
    loaded_kw: Decimal
    tariff_cents_per_kwh: int = Field(ge=0)
    overhead: Decimal
    residual: Decimal
    host_margin: Decimal
    processor_pct: Decimal | None = None
    processor_fixed_cents: int | None = Field(default=None, ge=0)
    expected_hours_per_txn: Decimal | None = None
    source: str = Field(min_length=1, max_length=64)
    effective_from: datetime

    @model_validator(mode="after")
    def _one_scope(self) -> PricingCostInput:
        if (self.device_id is None) == (self.class_id is None):
            raise ValueError("cost input is per device or per class")
        if self.loaded_kw < 0:
            raise ValueError("loaded_kw must be >= 0")
        return self


class PricingAlert(BaseModel):
    """Pool-level when device_id is null. Separate from fleet alerts."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    pool_id: str | None = None
    device_id: uuid.UUID | None = None
    kind: PricingAlertKind
    state: PricingAlertState
    first_seen: datetime
    last_seen: datetime
    resolved_at: datetime | None = None
    detail: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _scope(self) -> PricingAlert:
        if self.pool_id is None and self.device_id is None:
            raise ValueError("pricing alert needs a pool_id or a device_id")
        return self


def pool_price_key(round_id: str, pool_id: str) -> str:
    return f"{round_id}|{pool_id}"


def persist_dump(model: BaseModel) -> dict[str, Any]:
    """JSON dump including Field(exclude=True) secrets needed to survive a bounce."""

    data = model.model_dump(mode="json")
    for name in (
        "accounting_backend",
        "enroll_token_hash",
        "enroll_token_used_hash",
        "device_secret_hash",
        "secret_hash",
        "ticket",
        "ruleset_version",
        "failed_at",
        "close_requested_at",
    ):
        if hasattr(model, name):
            data[name] = getattr(model, name)
    return data
