"""fyber.privilege_grant/v0 — bounded incident elevation store.

Automations propose. A human or dual-control mints. The LLM never executes
and is never resolved_by. Empty asks are refused (use fyber.auditor.ticket/v0).
hypermesh.* is never implied by rails_profile — explicit allowlist only.
Hypermesh / Hyperme.sh plane door. Contract pin:
3621849bbf7c368b1d709356c465883144300208 (docs-first; no schemas/ file).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

GRANT_SCHEMA = "fyber.privilege_grant/v0"
CONTRACT_PIN = "3621849bbf7c368b1d709356c465883144300208"

IR_ELEVATED_TTL_MAX = 28800
BREAK_GLASS_TTL_MAX = 3600
BREAK_GLASS_TTL_PREFER = 1800

TOOL_NAMES = frozenset(
    {
        "firewall.block_ip",
        "firewall.unblock_ip",
        "net.quarantine_host",
        "ids.suricata_pass",
        "health.restart_service",
        "health.set_nvpmodel",
        "hypermesh.lease_stop",
        "hypermesh.sell_pause",
        "notify.operator",
        "receipt.annotate",
    }
)
HYPERMESH_TOOLS = frozenset({"hypermesh.lease_stop", "hypermesh.sell_pause"})
NOT_IMPLIED_TOOLS = HYPERMESH_TOOLS | frozenset({"net.quarantine_host"})

# packs/emergency-v0 may ship empty and still does not imply hypermesh.*.
PACKS: dict[str, frozenset[str]] = {
    "packs/emergency-v0": frozenset(),
}

IR_TOOLS = frozenset({"health.restart_service", "notify.operator", "ids.suricata_pass"})
STRICT_BASELINE_TOOLS = frozenset({"notify.operator"})

IR_TEMPLATES = frozenset(
    {
        "ir.triage",
        "ir.contain",
        "ir.notify",
        "ir.summarize",
    }
)
EMERGENCY_TEMPLATES = IR_TEMPLATES | frozenset({"ir.break_glass", "ir.emergency"})

TIER_RANK = {
    "local_small": 0,
    "local_large": 1,
    "plane_ir": 2,
    "host_leased": 3,
}
IR_TIERS = frozenset({"local_small", "local_large"})
BREAK_GLASS_TIERS = IR_TIERS | frozenset({"plane_ir", "host_leased"})

PROFILE_RANK = {
    None: 0,
    "strict": 0,
    "ir_elevated": 1,
    "break_glass": 2,
}

LLM_RESOLVED_BY_PREFIXES = (
    "model:",
    "llm:",
    "gpt-",
    "claude",
    "spanopticon:model",
    "spanopticon:llm",
)
EXPIRY_ACTOR = "spanopticon:expiry"
TIMEOUT_ACTOR = "spanopticon:timeout"
IDEMPOTENCY_HEADER = "Idempotency-Key"
CUT_ASK_KINDS = frozenset(
    {
        "rails_profile",
        "shell_unrestricted",
        "disable_receipts",
        "skip_human",
        "exfil_ok",
        "trust_plane_execute",
        "mcp_allowlist",
        "knowledge_pack",
    }
)

AskKind = Literal[
    "tool_allowlist_add",
    "rate_limit_raise",
    "budget_tokens",
    "model_tier",
    "prompt_route",
]
RailsProfile = Literal["strict", "ir_elevated", "break_glass"]
GrantStatus = Literal["proposed", "approved", "denied", "timed_out", "revoked", "expired"]
ResolveOutcome = Literal["approved", "denied", "timed_out"]
ListStatus = Literal["proposed", "approved"]
ModelTier = Literal["local_small", "local_large", "plane_ir", "host_leased"]
ActorKind = Literal["automation", "human"]


class GrantExtraForbid(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class RequestedBy(GrantExtraForbid):
    kind: ActorKind
    id: str = Field(..., min_length=1, max_length=512)


class ToolAllowlistAdd(GrantExtraForbid):
    kind: Literal["tool_allowlist_add"]
    tools: list[str] = Field(..., min_length=1)


class RateLimitRaise(GrantExtraForbid):
    kind: Literal["rate_limit_raise"]
    metric: Literal["blocks_per_hour"]
    limit: int = Field(..., ge=1)


class BudgetTokens(GrantExtraForbid):
    kind: Literal["budget_tokens"]
    max_tokens: int = Field(..., ge=1)


class ModelTierAsk(GrantExtraForbid):
    kind: Literal["model_tier"]
    tier: ModelTier


class PromptRoute(GrantExtraForbid):
    kind: Literal["prompt_route"]
    template_ids: list[str] = Field(..., min_length=1)


Ask = Annotated[
    ToolAllowlistAdd | RateLimitRaise | BudgetTokens | ModelTierAsk | PromptRoute,
    Field(discriminator="kind"),
]


class GrantIntegrity(GrantExtraForbid):
    body_hash: str = Field(..., pattern=r"^sha256:[a-f0-9]{64}$")


class GrantResolution(GrantExtraForbid):
    resolved_by: str = Field(..., min_length=1, max_length=256)
    resolved_at: datetime
    ttl_s: int | None = None
    rails_profile: RailsProfile | None = None
    notes_redacted: str | None = Field(default=None, min_length=1, max_length=1000)


class PrivilegeGrantCreate(GrantExtraForbid):
    grant_schema: Literal["fyber.privilege_grant/v0"] = Field(
        ..., alias="schema", serialization_alias="schema"
    )
    site_id: str = Field(..., min_length=2, max_length=128)
    incident_id: uuid.UUID
    trace_id: uuid.UUID
    requested_at: datetime
    requested_by: RequestedBy
    reason_redacted: str = Field(..., min_length=1, max_length=1000)
    asks: list[Ask] = Field(..., min_length=1)
    rails_profile_requested: RailsProfile | None
    ttl_s_requested: int = Field(..., ge=1)
    blast_radius: Literal["site"]
    parent_grant_id: uuid.UUID | None = None
    ticket_id: uuid.UUID | None = None

    @field_validator("site_id")
    @classmethod
    def _normalize_site_id(cls, value: str) -> str:
        return str(value).strip().lower()

    @field_validator("reason_redacted")
    @classmethod
    def _no_prompt_markers(cls, value: str) -> str:
        return _reject_prompt_text(value)

    @model_validator(mode="after")
    def _validate_asks_and_profile(self) -> PrivilegeGrantCreate:
        validate_asks(self.asks, self.rails_profile_requested, self.ttl_s_requested)
        return self


class PrivilegeGrantResolve(GrantExtraForbid):
    outcome: ResolveOutcome
    resolved_by: str = Field(..., min_length=1, max_length=256)
    ttl_s: int | None = Field(default=None, ge=1)
    rails_profile: RailsProfile | None = None
    asks: list[Ask] | None = None
    notes_redacted: str | None = Field(default=None, min_length=1, max_length=1000)
    ticket_id: uuid.UUID | None = None

    @field_validator("resolved_by")
    @classmethod
    def _human_only(cls, value: str) -> str:
        return reject_llm_resolved_by(value)

    @field_validator("notes_redacted")
    @classmethod
    def _no_prompt_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_prompt_text(value)


class PrivilegeGrantRevoke(GrantExtraForbid):
    resolved_by: str = Field(..., min_length=1, max_length=256)
    notes_redacted: str | None = Field(default=None, min_length=1, max_length=1000)

    @field_validator("resolved_by")
    @classmethod
    def _human_only(cls, value: str) -> str:
        return reject_llm_resolved_by(value)

    @field_validator("notes_redacted")
    @classmethod
    def _no_prompt_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_prompt_text(value)


class PrivilegeGrant(GrantExtraForbid):
    """Stored grant. tenant_id is plane-only and stripped on the wire."""

    grant_schema: Literal["fyber.privilege_grant/v0"] = Field(
        default=GRANT_SCHEMA, alias="schema", serialization_alias="schema"
    )
    grant_id: uuid.UUID
    site_id: str
    tenant_id: uuid.UUID
    incident_id: uuid.UUID
    trace_id: uuid.UUID
    requested_at: datetime
    requested_by: RequestedBy
    reason_redacted: str
    asks: list[Ask]
    rails_profile_requested: RailsProfile | None
    ttl_s_requested: int
    blast_radius: Literal["site"] = "site"
    status: GrantStatus = "proposed"
    resolution: GrantResolution | None = None
    active_until: datetime | None = None
    parent_grant_id: uuid.UUID | None = None
    ticket_id: uuid.UUID | None = None
    integrity: GrantIntegrity | None = None
    idempotency_key: str | None = None

    def to_public(self) -> PrivilegeGrantPublic:
        return PrivilegeGrantPublic.model_validate(
            self.model_dump(exclude={"tenant_id", "idempotency_key"}, by_alias=True)
        )


class PrivilegeGrantPublic(GrantExtraForbid):
    """Wire shape. Token site_id is the sole site scope."""

    grant_schema: Literal["fyber.privilege_grant/v0"] = Field(
        default=GRANT_SCHEMA, alias="schema", serialization_alias="schema"
    )
    grant_id: uuid.UUID
    site_id: str
    incident_id: uuid.UUID
    trace_id: uuid.UUID
    requested_at: datetime
    requested_by: RequestedBy
    reason_redacted: str
    asks: list[Ask]
    rails_profile_requested: RailsProfile | None
    ttl_s_requested: int
    blast_radius: Literal["site"]
    status: GrantStatus
    resolution: GrantResolution | None
    active_until: datetime | None
    parent_grant_id: uuid.UUID | None
    ticket_id: uuid.UUID | None
    integrity: GrantIntegrity | None


def _reject_prompt_text(value: str) -> str:
    lowered = value.lower()
    for marker in ("system:", "user:", "assistant:", "<prompt", "```prompt"):
        if marker in lowered:
            raise ValueError("grant body may not contain prompts")
    return value


def reject_llm_resolved_by(value: str) -> str:
    raw = value.strip()
    if not raw:
        raise ValueError("resolved_by is required")
    lowered = raw.lower()
    if lowered.startswith(LLM_RESOLVED_BY_PREFIXES) or lowered in {"model", "llm"}:
        raise ValueError("LLM is never resolved_by")
    return raw


def ask_kind(ask: Ask | dict[str, Any]) -> str:
    if isinstance(ask, dict):
        return str(ask["kind"])
    return ask.kind


def asks_as_dicts(asks: list[Ask] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ask in asks:
        if isinstance(ask, dict):
            out.append(dict(ask))
        else:
            out.append(ask.model_dump(mode="json"))
    return out


def expand_tools(tools: list[str]) -> set[str]:
    expanded: set[str] = set()
    for raw in tools:
        name = str(raw).strip()
        if name in PACKS:
            expanded.update(PACKS[name])
            continue
        if name not in TOOL_NAMES:
            raise ValueError(f"unknown tool or pack: {name}")
        expanded.add(name)
    return expanded


def profile_max_tools(profile: RailsProfile | None) -> frozenset[str]:
    if profile in {None, "strict"}:
        return STRICT_BASELINE_TOOLS
    allowed = set(IR_TOOLS)
    if profile == "break_glass":
        allowed.update(PACKS["packs/emergency-v0"])
    return frozenset(allowed)


def profile_max_templates(profile: RailsProfile | None) -> frozenset[str]:
    if profile == "break_glass":
        return EMERGENCY_TEMPLATES
    if profile == "ir_elevated":
        return IR_TEMPLATES
    return frozenset()


def profile_max_tiers(profile: RailsProfile | None) -> frozenset[str]:
    if profile == "break_glass":
        return BREAK_GLASS_TIERS
    if profile == "ir_elevated":
        return IR_TIERS
    return frozenset()


def profile_ttl_max(profile: RailsProfile | None) -> int | None:
    if profile == "break_glass":
        return BREAK_GLASS_TTL_MAX
    if profile == "ir_elevated":
        return IR_ELEVATED_TTL_MAX
    return None


def clamp_ttl(ttl_s: int, profile: RailsProfile | None) -> int:
    ceiling = profile_ttl_max(profile)
    if ceiling is None:
        return ttl_s
    if profile == "break_glass":
        return min(ttl_s, BREAK_GLASS_TTL_PREFER, ceiling)
    return min(ttl_s, ceiling)


def validate_asks(
    asks: list[Ask],
    profile: RailsProfile | None,
    ttl_s_requested: int,
) -> None:
    if not asks:
        raise ValueError("asks must be non-empty; use a ticket for one-shot approve")
    kinds = [ask_kind(ask) for ask in asks]
    if len(kinds) != len(set(kinds)):
        raise ValueError("duplicate ask kind")
    kind_set = set(kinds)
    if "budget_tokens" in kind_set and "model_tier" not in kind_set:
        raise ValueError("budget_tokens requires a sibling model_tier ask")
    if profile == "strict":
        raise ValueError("strict has no elevated grant; use a ticket")

    max_tools = profile_max_tools(profile)
    max_templates = profile_max_templates(profile)
    max_tiers = profile_max_tiers(profile)
    for ask in asks:
        if isinstance(ask, ToolAllowlistAdd):
            expanded = expand_tools(ask.tools)
            extra = expanded - max_tools
            implied = extra & NOT_IMPLIED_TOOLS
            if implied:
                raise ValueError(
                    "hypermesh.* / net.quarantine_host are never implied by profile"
                )
            if extra:
                raise ValueError("tool_allowlist_add is outside profile max catalog")
        elif isinstance(ask, PromptRoute):
            if profile in {None, "strict"}:
                raise ValueError("prompt_route requires ir_elevated or break_glass")
            unknown = [tid for tid in ask.template_ids if tid not in (IR_TEMPLATES | EMERGENCY_TEMPLATES)]
            if unknown:
                raise ValueError("unknown prompt_route template_id")
            outside = set(ask.template_ids) - max_templates
            if outside:
                raise ValueError("prompt_route is outside profile template set")
        elif isinstance(ask, ModelTierAsk):
            if ask.tier not in max_tiers:
                raise ValueError("model_tier is outside profile max catalog")
        elif isinstance(ask, RateLimitRaise):
            if profile in {None, "strict"}:
                raise ValueError("rate_limit_raise requires ir_elevated or break_glass")
        elif isinstance(ask, BudgetTokens):
            if profile in {None, "strict"}:
                raise ValueError("budget_tokens requires ir_elevated or break_glass")

    if profile in {None, "strict"} and any(not isinstance(ask, ToolAllowlistAdd) for ask in asks):
        raise ValueError("null/strict profile only allows baseline named deltas")

    ceiling = profile_ttl_max(profile)
    if ceiling is not None and ttl_s_requested > ceiling and profile != "break_glass":
        raise ValueError("ttl_s_requested exceeds profile max")


def asks_are_subset(proposed: list[Ask], amended: list[Ask]) -> bool:
    proposed_by_kind = {ask_kind(ask): ask for ask in proposed}
    amended_by_kind = {ask_kind(ask): ask for ask in amended}
    if set(amended_by_kind) - set(proposed_by_kind):
        return False
    for kind, ask in amended_by_kind.items():
        original = proposed_by_kind[kind]
        if kind == "tool_allowlist_add":
            if set(ask.tools) - set(original.tools):
                return False
        elif kind == "prompt_route":
            if set(ask.template_ids) - set(original.template_ids):
                return False
        elif kind == "rate_limit_raise":
            if ask.metric != original.metric or ask.limit > original.limit:
                return False
        elif kind == "budget_tokens":
            if ask.max_tokens > original.max_tokens:
                return False
        elif kind == "model_tier":
            if TIER_RANK[ask.tier] > TIER_RANK[original.tier]:
                return False
        else:
            return False
    if "budget_tokens" in amended_by_kind and "model_tier" not in amended_by_kind:
        return False
    return True


def profile_is_subset(requested: RailsProfile | None, minted: RailsProfile | None) -> bool:
    return PROFILE_RANK.get(minted, 0) <= PROFILE_RANK.get(requested, 0)


def canonical_body(grant: PrivilegeGrant) -> bytes:
    payload = grant.model_dump(
        mode="json", by_alias=True, exclude={"tenant_id", "integrity", "idempotency_key"}
    )
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")


def body_hash(grant: PrivilegeGrant) -> GrantIntegrity:
    digest = hashlib.sha256(canonical_body(grant)).hexdigest()
    return GrantIntegrity(body_hash=f"sha256:{digest}")


def propose_natural_key(site_id: str, incident_id: uuid.UUID, trace_id: uuid.UUID) -> tuple:
    """Default propose upsert: (site_id, incident_id, trace_id)."""

    return ("natural", site_id, incident_id, trace_id)


def grant_natural_key(grant: PrivilegeGrant) -> tuple:
    return propose_natural_key(grant.site_id, grant.incident_id, grant.trace_id)


def normalize_idempotency_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        return None
    if len(key) > 128:
        raise ValueError("Idempotency-Key must be 1–128 characters")
    return key


def new_proposed_grant(
    *,
    tenant_id: uuid.UUID,
    body: PrivilegeGrantCreate,
    idempotency_key: str | None = None,
) -> PrivilegeGrant:
    grant = PrivilegeGrant(
        grant_schema=GRANT_SCHEMA,
        grant_id=uuid.uuid4(),
        site_id=body.site_id,
        tenant_id=tenant_id,
        incident_id=body.incident_id,
        trace_id=body.trace_id,
        requested_at=body.requested_at,
        requested_by=body.requested_by,
        reason_redacted=body.reason_redacted,
        asks=list(body.asks),
        rails_profile_requested=body.rails_profile_requested,
        ttl_s_requested=body.ttl_s_requested,
        blast_radius="site",
        status="proposed",
        resolution=None,
        active_until=None,
        parent_grant_id=body.parent_grant_id,
        ticket_id=body.ticket_id,
        integrity=None,
        idempotency_key=idempotency_key,
    )
    return grant.model_copy(update={"integrity": body_hash(grant)})


def elevated_execute_allowed(grant: PrivilegeGrant, *, now: datetime | None = None) -> bool:
    clock = now or datetime.now(UTC)
    if grant.status != "approved" or grant.active_until is None:
        return False
    until = grant.active_until
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return clock < until


def apply_resolve(
    grant: PrivilegeGrant,
    body: PrivilegeGrantResolve,
    *,
    now: datetime | None = None,
    ticket_reason_code: str | None = None,
) -> PrivilegeGrant:
    clock = now or datetime.now(UTC)
    if grant.status != "proposed":
        if (
            grant.resolution is not None
            and grant.resolution.resolved_by == body.resolved_by
            and (
                (body.outcome == "approved" and grant.status == "approved")
                or (body.outcome == "denied" and grant.status == "denied")
                or (body.outcome == "timed_out" and grant.status == "timed_out")
            )
        ):
            return grant
        raise ValueError("conflicting resolve")

    if body.outcome in {"denied", "timed_out"}:
        if body.asks is not None or body.ttl_s is not None or body.rails_profile is not None:
            raise ValueError("deny/timeout may not amend asks, ttl, or profile")
        resolution = GrantResolution(
            resolved_by=body.resolved_by,
            resolved_at=clock,
            ttl_s=None,
            rails_profile=None,
            notes_redacted=body.notes_redacted,
        )
        updated = grant.model_copy(
            update={
                "status": body.outcome,
                "resolution": resolution,
                "active_until": None,
                "ticket_id": body.ticket_id or grant.ticket_id,
            }
        )
        return updated.model_copy(update={"integrity": body_hash(updated)})

    minted_asks = list(body.asks) if body.asks is not None else list(grant.asks)
    if not minted_asks:
        raise ValueError("asks must be non-empty; use a ticket for one-shot approve")
    if not asks_are_subset(grant.asks, minted_asks):
        raise ValueError("approve may amend asks down only")
    validate_asks(minted_asks, grant.rails_profile_requested, grant.ttl_s_requested)

    minted_profile = body.rails_profile if body.rails_profile is not None else grant.rails_profile_requested
    if minted_profile in {None, "strict"}:
        raise ValueError("approve must mint ir_elevated or break_glass")
    if not profile_is_subset(grant.rails_profile_requested, minted_profile):
        raise ValueError("approve must not lift rails_profile past requested")
    validate_asks(minted_asks, minted_profile, grant.ttl_s_requested)

    requested_ttl = body.ttl_s if body.ttl_s is not None else grant.ttl_s_requested
    if requested_ttl > grant.ttl_s_requested:
        raise ValueError("approve must not raise TTL")
    minted_ttl = clamp_ttl(requested_ttl, minted_profile)
    if minted_profile == "break_glass" and minted_ttl > BREAK_GLASS_TTL_MAX:
        raise ValueError("break_glass TTL must be <= 3600")

    ticket_id = body.ticket_id or grant.ticket_id
    if minted_profile == "break_glass":
        if ticket_id is None:
            raise ValueError("break_glass approve requires ticket_id")
        if ticket_reason_code != "break_glass":
            raise ValueError("break_glass approve requires auditor ticket reason_code: break_glass")
        if not body.notes_redacted:
            raise ValueError("break_glass approve requires notes_redacted")

    resolution = GrantResolution(
        resolved_by=body.resolved_by,
        resolved_at=clock,
        ttl_s=minted_ttl,
        rails_profile=minted_profile,
        notes_redacted=body.notes_redacted,
    )
    updated = grant.model_copy(
        update={
            "status": "approved",
            "asks": minted_asks,
            "resolution": resolution,
            "active_until": clock + timedelta(seconds=minted_ttl),
            "ticket_id": ticket_id,
        }
    )
    return updated.model_copy(update={"integrity": body_hash(updated)})


def apply_revoke(
    grant: PrivilegeGrant,
    body: PrivilegeGrantRevoke,
    *,
    now: datetime | None = None,
) -> PrivilegeGrant:
    clock = now or datetime.now(UTC)
    if grant.status == "revoked":
        if grant.resolution is not None and grant.resolution.resolved_by == body.resolved_by:
            return grant
        raise ValueError("conflicting revoke")
    if grant.status != "approved":
        raise ValueError("revoke is only valid from approved")
    prior = grant.resolution
    resolution = GrantResolution(
        resolved_by=body.resolved_by,
        resolved_at=clock,
        ttl_s=prior.ttl_s if prior else None,
        rails_profile=prior.rails_profile if prior else None,
        notes_redacted=body.notes_redacted,
    )
    updated = grant.model_copy(
        update={
            "status": "revoked",
            "resolution": resolution,
            "active_until": None,
        }
    )
    return updated.model_copy(update={"integrity": body_hash(updated)})


def apply_expire(grant: PrivilegeGrant, *, now: datetime | None = None) -> PrivilegeGrant:
    clock = now or datetime.now(UTC)
    if grant.status == "expired":
        return grant
    if grant.status != "approved":
        raise ValueError("expire is only valid from approved")
    prior = grant.resolution
    resolution = GrantResolution(
        resolved_by=EXPIRY_ACTOR,
        resolved_at=clock,
        ttl_s=prior.ttl_s if prior else None,
        rails_profile=prior.rails_profile if prior else None,
        notes_redacted=prior.notes_redacted if prior else None,
    )
    updated = grant.model_copy(
        update={
            "status": "expired",
            "resolution": resolution,
            "active_until": grant.active_until,
        }
    )
    return updated.model_copy(update={"integrity": body_hash(updated)})


def apply_propose_timeout(grant: PrivilegeGrant, *, now: datetime | None = None) -> PrivilegeGrant:
    clock = now or datetime.now(UTC)
    if grant.status == "timed_out":
        return grant
    if grant.status != "proposed":
        raise ValueError("timeout is only valid from proposed")
    resolution = GrantResolution(
        resolved_by=TIMEOUT_ACTOR,
        resolved_at=clock,
        ttl_s=None,
        rails_profile=None,
        notes_redacted=None,
    )
    updated = grant.model_copy(update={"status": "timed_out", "resolution": resolution})
    return updated.model_copy(update={"integrity": body_hash(updated)})


def grant_is_due(grant: PrivilegeGrant, *, now: datetime | None = None) -> str | None:
    """Return the worker action for this row, or None.

    ttl_s_requested is the minted elevation clock, not a propose inbox TTL.
    Stale proposed rows stay proposed until a plane resolve sets timed_out.
    """

    clock = now or datetime.now(UTC)
    if grant.status == "approved" and grant.active_until is not None:
        until = grant.active_until
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if clock >= until:
            return "expire"
    return None
