"""products/hypermesh SQLAlchemy models; table names and schema preserved."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column

from controlplane_db.base import Base


import controlplane_db.models as _platform_models  # noqa: F401; register FK targets

class CertificationStateColumn(TypeDecorator):
    """Keep the existing database encoding readable by older plane deployments."""

    impl = String(32)
    cache_ok = True

    def process_result_value(self, value, dialect):
        return "uncertified" if value == "never-run" else value

    def process_bind_param(self, value, dialect):
        return "never-run" if value == "uncertified" else value


class HostOrganizationBinding(Base):
    """Default host organization owned by one verified identity in a tenant."""

    __tablename__ = "host_organization_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "tenant_id"],
            ["organizations.id", "organizations.tenant_id"],
            name="fk_host_org_binding_organization_tenant",
            ondelete="CASCADE",
        ),
        UniqueConstraint("organization_id", name="uq_host_org_binding_organization"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    keycloak_sub: Mapped[str] = mapped_column(String(512), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class HypermeshHardwareClass(Base):
    """Hypermesh hardware class registry (one marketplace tenant)."""

    __tablename__ = "hypermesh_hardware_classes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "class_id", name="uq_hm_hw_class_tenant_id"),
        Index("ix_hm_hw_classes_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    vendor: Mapped[str] = mapped_column(String(64), nullable=False)
    sku: Mapped[str] = mapped_column(String(128), nullable=False)
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    memory_gb: Mapped[int] = mapped_column(Integer, nullable=False)
    public_sku: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    path_b_suite_id: Mapped[str] = mapped_column(String(64), nullable=False)
    hourly_rate_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    advertised_envelope: Mapped[str | None] = mapped_column(Text, nullable=True)


class HypermeshDevice(Base):
    """Hypermesh enrolled box. Secrets are hashes only."""

    __tablename__ = "hypermesh_devices"
    __table_args__ = (
        Index("uq_hm_devices_tenant_serial", "tenant_id", "serial", unique=True,
              postgresql_where=text("archived_at IS NULL")),
        Index("uq_hm_devices_tenant_host_name", "tenant_id", "host_name", unique=True,
              postgresql_where=text("archived_at IS NULL AND enrolled AND host_name IS NOT NULL")),
        Index("uq_hm_devices_wg_key", "wg_public_key", unique=True,
              postgresql_where=text("wg_public_key IS NOT NULL")),
        Index("ix_hm_devices_tenant", "tenant_id"),
        Index("ix_hm_devices_tenant_site", "tenant_id", "site_id"),
        Index("ix_hm_devices_pending_owner_close", "tenant_id", "owner_close_requested_at",
              postgresql_where=text("owner_close_requested_at IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    host_org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    host_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    serial: Mapped[str] = mapped_column(String(128), nullable=False)
    path_a: Mapped[dict] = mapped_column(JSONB, nullable=False)
    path_b_state: Mapped[str] = mapped_column(CertificationStateColumn(), nullable=False)
    loaded_instance_state: Mapped[str] = mapped_column(String(32), nullable=False)
    loaded_catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enroll_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enroll_token_used_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enroll_token_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    device_secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credential_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    enrolled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_path_b_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    environment_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_environment_hash: Mapped[str | None] = mapped_column(String(71), nullable=True)
    certified_environment_hash: Mapped[str | None] = mapped_column(String(71), nullable=True)
    last_image_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_loaded_model_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_uptime_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_thermal_c: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    usdc_pubkey: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sell_state: Mapped[str] = mapped_column(String(16), nullable=False, default="n/a")
    site_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="host")
    host_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="model", server_default=text("'model'")
    )
    private_host: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    leaser_selling_hold: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    admin_selling_hold: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    reboot_required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    owner_close_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lab: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    hardware_shape_signature: Mapped[str | None] = mapped_column(String(71), nullable=True)
    required_certification_protocol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    wg_public_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class HypermeshCatalogEntry(Base):
    """Hypermesh P2 catalog row.

    file_hash is GGUF content sha256 (null until soak stamps it).
    image_ref is the OCI container ref for lease_start (null until pinned).
    """

    __tablename__ = "hypermesh_catalog"
    benchmark_revision: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    benchmark_envelope: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    __table_args__ = (
        UniqueConstraint("tenant_id", "catalog_id", name="uq_hm_catalog_tenant_id"),
        Index("ix_hm_catalog_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    catalog_id: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_name: Mapped[str] = mapped_column(String(256), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    image_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    quant: Mapped[str | None] = mapped_column(String(32), nullable=True)
    format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    runtime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    advertised_context: Mapped[int | None] = mapped_column(Integer, nullable=True)
    certified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tokens_per_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    per_1k_token_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    loaded_hour_min_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="seed", server_default=text("'seed'")
    )
    admission_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    onboarding_source_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)


class HypermeshLease(Base):
    gateway_run_state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="running")
    accounting_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    accounting_reconciliation: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    accounting_quantity: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    accounting_expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    accounting_backend: Mapped[str | None] = mapped_column(String(16), nullable=True)
    financial_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    financial_retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payout_terms: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    processing_fee_binding: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    host_certified_at_start: Mapped[bool | None] = mapped_column(Boolean)
    offer_request_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    protection_policy_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    protection_requirements: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    private_model: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    __tablename__ = "hypermesh_leases"
    __table_args__ = (
        CheckConstraint(
            "gateway_run_state IN ('running', 'paused', 'draining', 'cancelled')",
            name="ck_hypermesh_lease_gateway_run_state",
        ),
        CheckConstraint("protection_policy_version = 1 AND protection_requirements IN ('[]'::jsonb, '[\"physical_memory\"]'::jsonb, '[\"confidential_execution\"]'::jsonb, '[\"physical_memory\",\"confidential_execution\"]'::jsonb, '[\"confidential_execution\",\"physical_memory\"]'::jsonb)", name="ck_hm_lease_protection"),
        CheckConstraint(
            "(financial_activity_at IS NULL AND financial_retain_until IS NULL) OR "
            "(financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL "
            "AND financial_retain_until > financial_activity_at)",
            name="ck_hypermesh_leases_financial_clock",
        ),
        Index("ix_hypermesh_leases_financial_due", "financial_retain_until"),
        Index("ix_hm_leases_tenant", "tenant_id"),
        # Heartbeat-loss sweep reads only live leases (migration 0058).
        Index(
            "ix_hm_leases_tenant_live",
            "tenant_id",
            "status",
            postgresql_where=text("status IN ('starting', 'active')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    renter_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    renter_organization_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    host_org_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    reserved_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    billing_record_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Legacy card checkout columns. Nothing writes them; they stay so the
    # schema change is additive. Old rows keep their values.
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    processing_fee_policy: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    creation_intent: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    refund_pending: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    payment_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    gross_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_amount_atoms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    payment_test_credit_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    token_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    loaded_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    self_use: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="renter")
    # Opaque owner-acknowledged HTTP reference; never an AIuditor SQL join/FK.
    contract_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    contract_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ruleset_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    throughput_map_version: Mapped[str | None] = mapped_column(String(96), nullable=True)


class HypermeshJob(Base):
    lab_binding: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    certification_evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    certification_policy: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    sandbox_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    result_effects_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    environment_hash: Mapped[str | None] = mapped_column(String(71), nullable=True)
    __tablename__ = "hypermesh_jobs"
    __table_args__ = (
        Index("ix_hm_jobs_tenant", "tenant_id"),
        Index("ix_hm_jobs_pending_device", "tenant_id", "device_id", "created_at", "id", postgresql_where=text("status = 'pending'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    suite_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    image_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    lease_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    file_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    runtime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ticket: Mapped[str | None] = mapped_column(Text, nullable=True)
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sell_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    dispatch_skip_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)


class HypermeshTunnel(Base):
    """One WireGuard peer per host. The lease is a ticket. Private keys never go on the event bus."""

    __tablename__ = "hypermesh_tunnels"
    __table_args__ = (Index("ix_hm_tunnels_tenant", "tenant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    lease_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    assigned_gateway_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(256), nullable=False)
    server_public_key: Mapped[str] = mapped_column(String(128), nullable=False)
    server_private_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    peer_public_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    peer_private_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    allowed_ips: Mapped[str] = mapped_column(String(64), nullable=False)
    client_address: Mapped[str] = mapped_column(String(64), nullable=False)
    ack_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(Text)
    revoke_reason: Mapped[str | None] = mapped_column(String(64))


class HypermeshScorecard(Base):
    """Host scorecard report. decode_tok_s stays null until a timed sample."""

    certification_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    environment_hash: Mapped[str | None] = mapped_column(String(71), nullable=True)

    __tablename__ = "hypermesh_scorecards"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "device_id", "catalog_id", name="uq_hm_scorecard_device_catalog"
        ),
        Index("ix_hm_scorecards_tenant", "tenant_id"),
        Index(
            "uq_hm_scorecard_source",
            "source_repo",
            "source_commit",
            "source_path",
            unique=True,
            postgresql_where=text(
                "source_repo IS NOT NULL AND source_commit IS NOT NULL "
                "AND source_path IS NOT NULL"
            ),
        ),
        Index(
            "uq_hm_scorecard_content",
            "content_sha256",
            unique=True,
            postgresql_where=text("content_sha256 IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    catalog_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    serial: Mapped[str] = mapped_column(String(128), nullable=False)
    image_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    runtime: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_pack: Mapped[str] = mapped_column(String(64), nullable=False)
    image_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    host_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_repo: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sample_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decode_tok_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    sustained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    thermal_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)




class HypermeshGateway(Base):
    """Fyber test-plane gateway. Service secret is hashed; not a host or renter key."""

    __tablename__ = "hypermesh_gateways"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_hm_gateways_tenant_name"),
        Index("ix_hm_gateways_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    wg_public_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credential_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="gateway")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshLeaseAudit(Base):
    """Lease status history a customer can export. No prompts, no keys."""

    __tablename__ = "hypermesh_lease_audit"
    __table_args__ = (
        Index("ix_hm_lease_audit_tenant", "tenant_id"),
        Index("ix_hm_lease_audit_tenant_lease", "tenant_id", "lease_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)


class HypermeshGatewayMetric(Base):
    """Tunnel/session counters from the Fyber gateway. No prompts, no keys."""

    __tablename__ = "hypermesh_gateway_metrics"
    __table_args__ = (Index("ix_hm_gateway_metrics_tenant", "tenant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    gateway_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    tunnel_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    bytes_in: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    bytes_out: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    handshake_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshTicket(Base):
    """Signed lease ticket. The blob is the grant; this is not a WG key."""

    __tablename__ = "hypermesh_tickets"
    __table_args__ = (Index("ix_hm_tickets_tenant", "tenant_id"),)

    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    assigned_gateway_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    client_address: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    exp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ticket: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="renter")


class HypermeshRevokedTicket(Base):
    """Lease ids the router must stop honoring. Does not drop the host WG peer."""

    __tablename__ = "hypermesh_revoked_tickets"
    __table_args__ = (Index("ix_hm_revoked_tickets_tenant", "tenant_id"),)

    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )


class HypermeshAuditorTicket(Base):
    """fyber.auditor.ticket/v0 plane inbox. Site receipt remains actuation SoT."""

    __tablename__ = "hypermesh_auditor_tickets"
    __table_args__ = (
        Index("ix_hm_auditor_tickets_tenant", "tenant_id"),
        Index("ix_hm_auditor_tickets_tenant_site", "tenant_id", "site_id"),
    )

    ticket_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    site_id: Mapped[str] = mapped_column(String(128), nullable=False)
    ticket_schema: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    receipt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    held_call_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    text_redacted: Mapped[str] = mapped_column(String(1000), nullable=False)
    display: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    resolution: Mapped[str | None] = mapped_column(String(16), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    patch: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    notes_redacted: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    site_acked_receipt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshPrivilegeGrant(Base):
    """fyber.privilege_grant/v0 plane store. Docs-first; no schemas/ file."""

    __tablename__ = "hypermesh_privilege_grants"
    __table_args__ = (
        Index("ix_hm_privilege_grants_tenant", "tenant_id"),
        Index("ix_hm_privilege_grants_tenant_site", "tenant_id", "site_id"),
        Index("ix_hm_privilege_grants_tenant_site_status", "tenant_id", "site_id", "status"),
        Index(
            "uq_hm_privilege_grants_natural",
            "tenant_id",
            "site_id",
            "incident_id",
            "trace_id",
            unique=True,
        ),
    )

    grant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    site_id: Mapped[str] = mapped_column(String(128), nullable=False)
    grant_schema: Mapped[str] = mapped_column(String(64), nullable=False)
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    trace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requested_by: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reason_redacted: Mapped[str] = mapped_column(String(1000), nullable=False)
    asks: Mapped[list] = mapped_column(JSONB, nullable=False)
    rails_profile_requested: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ttl_s_requested: Mapped[int] = mapped_column(Integer, nullable=False)
    blast_radius: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    resolution: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    parent_grant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    ticket_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    integrity: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class HypermeshSiteToken(Base):
    """Spanopticon machine/site token. SHA-256 at rest. Scoped to site_id.

    Not hm_gw_, not host device_secret, not a renter portal API key.
    """

    __tablename__ = "hypermesh_site_tokens"
    __table_args__ = (
        UniqueConstraint("secret_hash", name="uq_hm_site_tokens_secret_hash"),
        Index("ix_hm_site_tokens_tenant", "tenant_id"),
        Index("ix_hm_site_tokens_tenant_site", "tenant_id", "site_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    site_id: Mapped[str] = mapped_column(String(128), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    credential_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_by_sub: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HypermeshSite(Base):
    """A site_id and its owner organization. Site tokens act within it."""

    __tablename__ = "hypermesh_sites"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    site_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_org: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshSafetyFlag(Base):
    """One request flagged by automated safety screening, kept for review."""

    __tablename__ = "hypermesh_safety_flags"
    __table_args__ = (
        CheckConstraint(
            "category IN ('csam', 'self_harm', 'malware_intrusion', 'violent_extremism')",
            name="ck_hypermesh_safety_flag_category",
        ),
        CheckConstraint("action IN ('allow', 'block')", name="ck_hypermesh_safety_flag_action"),
        CheckConstraint("door IN ('chat', 'ir')", name="ck_hypermesh_safety_flag_door"),
        CheckConstraint(
            "(review_closed_at IS NULL AND reviewed_by IS NULL AND review_outcome IS NULL) OR "
            "(review_closed_at IS NOT NULL AND reviewed_by IS NOT NULL AND review_outcome IN "
            "('no_action', 'actioned', 'false_positive'))",
            name="ck_hypermesh_safety_flag_review",
        ),
        CheckConstraint("length(flagged_text) <= 16384", name="ck_hypermesh_safety_flag_text"),
        Index("ix_hypermesh_safety_flags_open", "tenant_id", "created_at"),
        Index("ix_hypermesh_safety_flags_lease", "tenant_id", "lease_id", "created_at"),
        Index(
            "ix_hypermesh_safety_flags_retention",
            text("coalesce(review_closed_at, created_at)"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    gateway_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    subject: Mapped[str] = mapped_column(String(256), nullable=False)
    door: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(128), nullable=False)
    classifier_version: Mapped[str] = mapped_column(String(64), nullable=False)
    flagged_text: Mapped[str] = mapped_column(Text, nullable=False)
    # Over the per-lease daily cap: counted, but the text is not kept.
    text_withheld: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    review_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    review_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)


class HypermeshDeviceHealth(Base):
    certification_protocols: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    """Latest agent health for one device. Heartbeat is the only writer."""

    __tablename__ = "hypermesh_device_health"
    __table_args__ = (
        CheckConstraint("model_cache_available_bytes IS NULL OR model_cache_available_bytes >= 0", name="ck_hypermesh_health_cache_available"),
        CheckConstraint(
            "last_sync_http_status IS NULL OR (last_sync_http_status >= 0 AND last_sync_http_status <= 599)",
            name="ck_hm_health_http_status",
        ),
        CheckConstraint(
            "handshake_age_s IS NULL OR handshake_age_s >= 0",
            name="ck_hm_health_handshake",
        ),
        CheckConstraint(
            "wg_pid IS NULL OR wg_pid >= 0",
            name="ck_hm_health_wg_pid",
        ),
        CheckConstraint(
            "wg_port IS NULL OR (wg_port >= 1 AND wg_port <= 65535)",
            name="ck_hm_health_wg_port",
        ),
        CheckConstraint(
            "lease_container_count IS NULL OR lease_container_count >= 0",
            name="ck_hm_health_containers",
        ),
        CheckConstraint(
            "build_commit IS NULL OR build_commit ~ '^[0-9a-f]{1,64}$'",
            name="ck_hm_health_build_commit",
        ),
        CheckConstraint(
            "disk_free_bytes IS NULL OR disk_free_bytes >= 0",
            name="ck_hm_health_disk_free",
        ),
        CheckConstraint(
            "model_cache_evictable_bytes IS NULL OR model_cache_evictable_bytes >= 0",
            name="ck_hm_health_cache_evictable",
        ),
        Index("ix_hm_device_health_tenant", "tenant_id"),
    )

    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    tunnel_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_sync_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    handshake_age_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wg_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wg_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_container_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    build_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    build_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    build_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    disk_free_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    model_cache_hashes: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    model_cache_available_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    model_cache_evictable_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sync_error_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class HypermeshFleetAlert(Base):
    """Open or resolved fleet alert. One open row per device and kind."""

    __tablename__ = "hypermesh_fleet_alerts"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('heartbeat_stale', 'handshake_stale', 'tunnel_sync_failing', 'build_drift')",
            name="ck_hm_fleet_alert_kind",
        ),
        CheckConstraint(
            "state IN ('open', 'resolved')",
            name="ck_hm_fleet_alert_state",
        ),
        Index("ix_hm_fleet_alerts_tenant", "tenant_id"),
        Index("ix_hm_fleet_alerts_device", "device_id"),
        Index(
            "uq_hm_fleet_alert_open",
            "device_id",
            "kind",
            unique=True,
            postgresql_where=text("state = 'open'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_devices.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(256), nullable=True)


class HypermeshFleetHealthConfig(Base):
    """Fleet windows and the deploy-set expected build. Not environment config."""

    __tablename__ = "hypermesh_fleet_health_config"
    __table_args__ = (
        CheckConstraint("heartbeat_stale_s >= 1", name="ck_hm_fleet_cfg_heartbeat"),
        CheckConstraint("handshake_stale_s >= 1", name="ck_hm_fleet_cfg_handshake"),
        CheckConstraint("sync_fail_s >= 1", name="ck_hm_fleet_cfg_sync"),
        CheckConstraint(
            "expected_build_commit IS NULL OR expected_build_commit ~ '^[0-9a-f]{1,64}$'",
            name="ck_hm_fleet_cfg_commit",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    heartbeat_stale_s: Mapped[int] = mapped_column(Integer, nullable=False, default=180)
    handshake_stale_s: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    sync_fail_s: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    expected_build_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)


class HypermeshPricingPool(Base):
    """One priced supply pool. pool_id is ``<class_id>@<region>``."""

    __tablename__ = "hypermesh_pricing_pools"
    __table_args__ = (
        CheckConstraint("kind IN ('P1', 'P2')", name="ck_hm_pricing_pool_kind"),
        CheckConstraint(
            "pool_id = class_id || '@' || region",
            name="ck_hm_pricing_pool_id_shape",
        ),
        Index("ix_hm_pricing_pools_tenant", "tenant_id"),
    )

    pool_id: Mapped[str] = mapped_column(String(129), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    region: Mapped[str] = mapped_column(
        String(64), nullable=False, default="default", server_default=text("'default'")
    )
    kind: Mapped[str] = mapped_column(String(2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshPricingRound(Base):
    """One realtime or day-ahead clearing. Lottery seed stays null until reveal."""

    __tablename__ = "hypermesh_pricing_rounds"
    __table_args__ = (
        CheckConstraint(
            "round_type IN ('realtime', 'day_ahead')",
            name="ck_hm_pricing_round_type",
        ),
        CheckConstraint(
            "char_length(ruleset_version) > 0",
            name="ck_hm_pricing_round_ruleset",
        ),
        CheckConstraint(
            "char_length(engine_version) > 0",
            name="ck_hm_pricing_round_engine",
        ),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_hm_pricing_round_request_hash",
        ),
        CheckConstraint(
            "lottery_seed_commit ~ '^[0-9a-f]{64}$'",
            name="ck_hm_pricing_round_seed_commit",
        ),
        CheckConstraint(
            "lottery_seed IS NULL OR lottery_seed ~ '^[0-9a-f]{1,128}$'",
            name="ck_hm_pricing_round_seed",
        ),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_hm_pricing_round_idempotency"),
        Index("ix_hm_pricing_rounds_tenant", "tenant_id"),
        Index("ix_hm_pricing_rounds_start", "tenant_id", "round_start"),
    )

    round_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    round_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    round_type: Mapped[str] = mapped_column(String(16), nullable=False)
    ruleset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    lottery_seed_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    lottery_seed: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshPoolPrice(Base):
    """Clearing result for one pool in one round, plus the state the next round sends."""

    __tablename__ = "hypermesh_pool_prices"
    __table_args__ = (
        CheckConstraint(
            "base_cents >= 0 AND next_base_cents >= 0 AND reserve_cents >= 0 "
            "AND cap_cents >= 0 AND next_ema_cents >= 0 "
            "AND (floor_cents IS NULL OR floor_cents >= 0)",
            name="ck_hm_pool_price_cents",
        ),
        CheckConstraint(
            "char_length(ruleset_version) > 0",
            name="ck_hm_pool_price_ruleset",
        ),
        Index("ix_hm_pool_prices_tenant", "tenant_id"),
    )

    round_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("hypermesh_pricing_rounds.round_id", ondelete="CASCADE"),
        primary_key=True,
    )
    pool_id: Mapped[str] = mapped_column(
        String(129),
        ForeignKey("hypermesh_pricing_pools.pool_id", ondelete="CASCADE"),
        primary_key=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    base_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    next_base_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    floor_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reserve_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    cap_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    utilization: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    demand_hours: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    supply_hours: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    supply_clamped: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reserve_source: Mapped[str] = mapped_column(String(64), nullable=False)
    rationed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    boost_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    boost_multiple: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    at_cap: Mapped[bool] = mapped_column(Boolean, nullable=False)
    at_floor: Mapped[bool] = mapped_column(Boolean, nullable=False)
    scarce: Mapped[bool] = mapped_column(Boolean, nullable=False)
    org_cap_applied: Mapped[bool] = mapped_column(Boolean, nullable=False)
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    ruleset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    boost: Mapped[dict] = mapped_column(JSONB, nullable=False)
    next_ema_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    trailing_state: Mapped[dict] = mapped_column(JSONB, nullable=False)
    supply_tiers: Mapped[list | None] = mapped_column(JSONB, nullable=True)


class HypermeshPricingOrder(Base):
    """Renter order. rungs is the max-price ladder the engine clears against."""

    __tablename__ = "hypermesh_orders"
    financial_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    financial_retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("(financial_activity_at IS NULL AND financial_retain_until IS NULL) OR (financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL AND financial_retain_until > financial_activity_at)", name="ck_hypermesh_orders_financial_clock"),
        Index("ix_hypermesh_orders_financial_due", "financial_retain_until"),
        CheckConstraint(
            "status IN ('open', 'filled', 'partial', 'unfilled', 'cancelled')",
            name="ck_hm_pricing_order_status",
        ),
        CheckConstraint("tip_cents >= 0 AND hours > 0", name="ck_hm_pricing_order_money"),
        Index("ix_hm_pricing_orders_tenant", "tenant_id"),
        Index("ix_hm_pricing_orders_org", "tenant_id", "org_id"),
    )

    order_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(String(128), nullable=False)
    pool_id: Mapped[str] = mapped_column(
        String(129),
        ForeignKey("hypermesh_pricing_pools.pool_id", ondelete="RESTRICT"),
        nullable=False,
    )
    rungs: Mapped[list] = mapped_column(JSONB, nullable=False)
    tip_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hours: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    pain: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    prepay_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshPricingFill(Base):
    """One awarded slice. pay_cents is per box-hour; total_cents is the slice."""

    __tablename__ = "hypermesh_fills"
    financial_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    financial_retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("(financial_activity_at IS NULL AND financial_retain_until IS NULL) OR (financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL AND financial_retain_until > financial_activity_at)", name="ck_hypermesh_fills_financial_clock"),
        Index("ix_hypermesh_fills_financial_due", "financial_retain_until"),
        CheckConstraint(
            "pay_cents >= 0 AND total_cents >= 0 AND tip_cents >= 0 AND hours > 0",
            name="ck_hm_pricing_fill_money",
        ),
        CheckConstraint(
            "char_length(ruleset_version) > 0 AND char_length(engine_version) > 0",
            name="ck_hm_pricing_fill_versions",
        ),
        UniqueConstraint(
            "round_id",
            "order_id",
            "pool_id",
            "rung_index",
            name="uq_hm_pricing_fill_natural",
        ),
        Index("ix_hm_pricing_fills_tenant", "tenant_id"),
        Index("ix_hm_pricing_fills_round", "round_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    round_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("hypermesh_pricing_rounds.round_id", ondelete="CASCADE"),
        nullable=False,
    )
    order_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("hypermesh_orders.order_id", ondelete="CASCADE"),
        nullable=False,
    )
    pool_id: Mapped[str] = mapped_column(
        String(129),
        ForeignKey("hypermesh_pricing_pools.pool_id", ondelete="RESTRICT"),
        nullable=False,
    )
    org_id: Mapped[str] = mapped_column(String(128), nullable=False)
    rung_index: Mapped[int] = mapped_column(Integer, nullable=False)
    hours: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_devices.id", ondelete="SET NULL"),
        nullable=True,
    )
    lease_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_leases.id", ondelete="SET NULL"),
        nullable=True,
    )
    pay_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    total_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    tip_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    lock_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ruleset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)


class HypermeshPricingCostInput(Base):
    """Floor inputs for one host device or one class, not both.

    processor_pct, processor_fixed_cents, and expected_hours_per_txn are the
    v0.1.1 token-price fee parameters. They stay null when this row is only a
    power/capex floor.
    """

    __tablename__ = "hypermesh_cost_inputs"
    __table_args__ = (
        CheckConstraint(
            "(device_id IS NOT NULL AND class_id IS NULL) "
            "OR (device_id IS NULL AND class_id IS NOT NULL)",
            name="ck_hm_pricing_cost_scope",
        ),
        CheckConstraint(
            "capex_cents >= 0 AND tariff_cents_per_kwh >= 0 AND loaded_kw >= 0",
            name="ck_hm_pricing_cost_nonneg",
        ),
        CheckConstraint(
            "processor_fixed_cents IS NULL OR processor_fixed_cents >= 0",
            name="ck_hm_pricing_cost_processor",
        ),
        Index("ix_hm_pricing_cost_tenant", "tenant_id"),
        Index("ix_hm_pricing_cost_device", "device_id"),
        Index("ix_hm_pricing_cost_class", "tenant_id", "class_id", "effective_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_devices.id", ondelete="CASCADE"),
        nullable=True,
    )
    class_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    capex_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    loaded_kw: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    tariff_cents_per_kwh: Mapped[int] = mapped_column(Integer, nullable=False)
    overhead: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    residual: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    host_margin: Mapped[Decimal] = mapped_column(Numeric, nullable=False)
    processor_pct: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    processor_fixed_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_hours_per_txn: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshPricingAlert(Base):
    """Open or resolved pricing alert. Pool-level rows leave device_id null.

    Fleet alerts stay on hypermesh_fleet_alerts. That table's device_id is
    NOT NULL, its open unique index is (device_id, kind), and its kind check
    is the four fleet-health conditions. A degraded-round alert is per pool
    and often has no device. Null device_id would not conflict in that
    unique index, so pricing alerts are a separate table.
    """

    __tablename__ = "hypermesh_pricing_alerts"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('degraded_rounds', 'engine_unreachable')",
            name="ck_hm_pricing_alert_kind",
        ),
        CheckConstraint(
            "state IN ('open', 'resolved')",
            name="ck_hm_pricing_alert_state",
        ),
        CheckConstraint(
            "pool_id IS NOT NULL OR device_id IS NOT NULL",
            name="ck_hm_pricing_alert_scope",
        ),
        Index("ix_hm_pricing_alerts_tenant", "tenant_id"),
        Index(
            "uq_hm_pricing_alert_open_pool",
            "tenant_id",
            "pool_id",
            "kind",
            unique=True,
            postgresql_where=text(
                "state = 'open' AND pool_id IS NOT NULL AND device_id IS NULL"
            ),
        ),
        Index(
            "uq_hm_pricing_alert_open_device",
            "tenant_id",
            "device_id",
            "kind",
            unique=True,
            postgresql_where=text("state = 'open' AND device_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    pool_id: Mapped[str | None] = mapped_column(
        String(129),
        ForeignKey("hypermesh_pricing_pools.pool_id", ondelete="CASCADE"),
        nullable=True,
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hypermesh_devices.id", ondelete="CASCADE"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(256), nullable=True)


class HypermeshHostRegistration(Base):
    """Immutable installation request; only hashes of locally held credentials."""

    __tablename__ = "hypermesh_host_registrations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["host_org_id", "tenant_id"], ["organizations.id", "organizations.tenant_id"],
            name="fk_hm_registration_org_tenant", ondelete="CASCADE",
        ),
        CheckConstraint("state IN ('pending', 'approved', 'denied', 'completed')",
                        name="ck_hm_registration_state"),
        Index("ix_hm_registration_owner", "tenant_id", "owner_sub"),
        Index("ix_hm_registration_outbox", "tenant_id", "created_at", "id",
              postgresql_where=text("enrollment_event IS NOT NULL AND event_forwarded_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    owner_sub: Mapped[str] = mapped_column(String(512), nullable=False)
    host_org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False)
    machine_identity: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    enrollment_event: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    event_forwarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("hypermesh_devices.id"), nullable=True, unique=True
    )


class HypermeshOnboardingRun(Base):
    """Frozen workload authority and one immutable result per owner installation."""
    __tablename__ = "hypermesh_onboarding_runs"
    __table_args__ = (
        Index("ix_hm_onboarding_device", "tenant_id", "device_id"),
        CheckConstraint("state IN ('planned', 'passed', 'failed')", name="ck_hm_onboarding_state"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hypermesh_devices.id"), nullable=False)
    registration_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("hypermesh_host_registrations.id"), nullable=True)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    agent_claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(512), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @classmethod
    def reserves_host(cls):
        """Only lab qualification waits for an explicit agent claim."""
        from sqlalchemy import or_

        return or_(cls.agent_claim_id.is_not(None),
                   cls.manifest["purpose"].as_string().is_distinct_from("lab-qualification-v1"))


class HypermeshModelRevision(Base):
    """Private upload session and immutable storage-version manifest."""

    __tablename__ = "hypermesh_model_revisions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "owner_sub", "request_id", name="uq_hm_revision_request"),
        CheckConstraint("size_bytes > 0 AND size_bytes <= 50000000000", name="ck_hm_revision_size"),
        CheckConstraint("state IN ('uploading', 'sealed', 'aborted', 'revoked', 'deleting', 'deleted')", name="ck_hm_revision_state"),
        Index("ix_hm_revision_owner", "tenant_id", "owner_sub", "created_at"),
    )

    inactivity_anchor_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    inactivity_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    inactivity_delete_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleanup_claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delete_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retention_hold: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    lifecycle_audit: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    owner_sub: Mapped[str] = mapped_column(String(512), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    license: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    manifest: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    storage_account: Mapped[str] = mapped_column(String(24), nullable=False)
    storage_container: Mapped[str] = mapped_column(String(63), nullable=False)
    sealed_files: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scan_evidence: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    inspection: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    inspection_failures: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    inspection_claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    inspection_claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scan_state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")


class HypermeshModelValidation(Base):
    """Private lab assignment and immutable admission target; never public catalog data."""

    __tablename__ = "hypermesh_model_validations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "owner_sub", "request_id", name="uq_hm_validation_request"),
        Index("ix_hm_validation_owner", "tenant_id", "owner_sub", "revision_id"),
        Index("ix_hm_validation_planned_device", "tenant_id", "lab_device_id", "created_at", "expires_at", postgresql_where=text("state = 'planned'")),
        CheckConstraint("state IN ('planned', 'reported', 'revoked', 'expired')", name="ck_hm_validation_state"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    owner_sub: Mapped[str] = mapped_column(String(512), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hypermesh_model_revisions.id"), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[dict] = mapped_column(JSONB, nullable=False)
    target_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    lab_job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, unique=True)
    lab_device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hypermesh_devices.id"), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshModelStorageHealth(Base):
    """Trusted physical storage inventory and operational health, never browser reports."""
    __tablename__ = "hypermesh_model_storage_health"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    account: Mapped[str] = mapped_column(String(24), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    physical_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    queue_age_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False)
    janitor_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    healthy: Mapped[bool] = mapped_column(Boolean, nullable=False)

class HypermeshModelPollClaim(Base):
    """Expiring per-device poll ownership shared by all API replicas."""

    __tablename__ = "hypermesh_model_poll_claims"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hypermesh_devices.id", ondelete="CASCADE"), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshModelAccountBudget(Base):
    """Account-wide entry reservations; contains no tenant or model data."""

    __tablename__ = "hypermesh_model_account_budgets"
    __table_args__ = (CheckConstraint("reserved_entries >= 0", name="ck_hm_account_entries"),)
    account: Mapped[str] = mapped_column(String(24), primary_key=True)
    reserved_entries: Mapped[int] = mapped_column(BigInteger, nullable=False)

class HypermeshPaymentCallbackClaim(Base):
    """Expiring callback ownership without holding a SQL connection remotely."""

    __tablename__ = "hypermesh_payment_callback_claims"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    billing_record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closure_lease_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))


class HypermeshProtectionApproval(Base):
    """Independent program decisions, never populated from agent diagnostics."""

    __tablename__ = "hypermesh_protection_approvals"
    __table_args__ = (
        Index("ix_hm_protection_device", "tenant_id", "device_id", "expires_at"),
        CheckConstraint("mode IN ('physical_memory', 'confidential_execution')", name="ck_hm_protection_mode"),
        CheckConstraint("expires_at > observed_at AND expires_at <= observed_at + interval '24 hours' AND reviewed_at >= observed_at AND reviewed_at < expires_at", name="ck_hm_protection_window"),
        CheckConstraint("evidence_sha256 ~ '^[0-9a-f]{64}$'", name="ck_hm_protection_digest"),
        CheckConstraint("(revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL) OR (revoked_at IS NOT NULL AND revoked_by IS NOT NULL AND length(revocation_reason) > 0 AND revoked_at >= reviewed_at)", name="ck_hm_protection_revocation"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    binding: Mapped[dict] = mapped_column(JSONB, nullable=False)
    evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)


class HypermeshViolationOperation(Base):
    __tablename__ = "hypermesh_violation_operations"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding: Mapped[str] = mapped_column(Text, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HypermeshModelOwnerClosure(Base):
    """Durable tenant/subject closure input for model retention, not identity state."""

    __tablename__ = "hypermesh_model_owner_closures"
    __table_args__ = (
        CheckConstraint("closed_at <= recorded_at", name="ck_hm_model_closure_time"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    owner_sub: Mapped[str] = mapped_column(String(512), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)



class HypermeshModelOwnerErasure(Base):
    """Minimal cumulative metadata erasure receipt; no paths or model content."""

    __tablename__ = "hypermesh_model_owner_erasures"
    __table_args__ = (
        CheckConstraint("revisions >= 0 AND validations >= 0 AND lease_targets >= 0", name="ck_hm_owner_erasure_counts"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    owner_sub: Mapped[str] = mapped_column(String(512), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revisions: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)
    validations: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)
    lease_targets: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)


class HypermeshSelfUseMember(Base):
    """Owner-approved organization membership limited to free self-use."""
    __tablename__ = "hypermesh_self_use_members"
    __table_args__ = (ForeignKeyConstraint(
        ["host_org_id", "tenant_id"], ["organizations.id", "organizations.tenant_id"],
        name="fk_hm_self_use_organization_tenant", ondelete="CASCADE"),)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    host_org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    member_subject: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    granted_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class HypermeshLabHostDesignation(Base):
    """Immutable authority receipt committed atomically with the host lab flag."""
    __tablename__ = 'hypermesh_lab_host_designations'
    __table_args__ = (Index('ix_hm_lab_designation_device', 'tenant_id', 'device_id', 'sequence'),)
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False, unique=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('hypermesh_devices.id'), nullable=False)
    previous_lab: Mapped[bool] = mapped_column(Boolean, nullable=False)
    lab: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actor_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    reason: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class HypermeshSoftwareCommand(Base):
    __tablename__ = "hypermesh_software_commands"
    __table_args__ = (
        Index("ix_hm_software_pending", "tenant_id", "device_id", unique=True,
              postgresql_where=text("status = 'pending'")),
        CheckConstraint("action IN ('update','revert')", name="ck_hm_software_action"),
        CheckConstraint("status IN ('pending','applied','failed')", name="ck_hm_software_status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    expected_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    target_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    running_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HypermeshGatewayControl(Base):
    """Tenant-wide gateway pause and drain flags shared by every replica."""

    __tablename__ = "hypermesh_gateway_control"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True,
    )
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    draining: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FleetPlan(Base):
    """Immutable benchmark configuration or an idempotent management request."""

    __tablename__ = "hypermesh_fleet_plans"
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    network: Mapped[str] = mapped_column(String(254), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    subject: Mapped[str] = mapped_column(String(512), nullable=False)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    terms: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FleetTarget(Base):
    """The owner and device resolved at the time a plan was accepted."""

    __tablename__ = "hypermesh_fleet_targets"
    __table_args__ = (
        Index("ix_hm_fleet_target_device", "tenant_id", "network", "device_id", "next_at"),
        Index("ix_hm_fleet_target_plan", "tenant_id", "network", "plan_id"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    network: Mapped[str] = mapped_column(String(254), primary_key=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    device_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
