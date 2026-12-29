"""Network and leaser fleet commands, scoped before resolving any target."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text, update

from controlplane_identity.internal_token import request_has_internal_token
from controlplane_api.config import settings
from hypermesh_service.host_registration import BROWSER_CLIENT, owner, principal
from hypermesh_service.lab_hosts import configured_network, network_admin, transaction
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.lease_operator_authority import require_current_network_operator
from hypermesh_service.models import (
    FleetPlan, FleetTarget, HypermeshDevice, HypermeshHardwareClass, HypermeshJob,
    HypermeshSoftwareCommand,
)
from hypermesh_service.onboarding_certification import sha, source_ok
from hypermesh_service.benchmark_matrix import RUNNERS, Approval, Artifact, checked_image, draft
from hypermesh_service.updates.control import SoftwareChange, SoftwareRequest, queue_software

MAX_TARGETS = 100
SUPPORTED_CLASSES = set(RUNNERS)
MODEL_ID = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
Role = Literal["admin", "leaser"]


class PrivateFleetRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request):
            response = await handler(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        return private


router = APIRouter(prefix="/hypermesh/fleet", tags=["benchmark-fleet"], route_class=PrivateFleetRoute)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelRevision(Strict):
    revision_id: UUID
    model_id: MODEL_ID
    title: str = Field(min_length=1, max_length=128)
    file_hash: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    source_ref: str = Field(max_length=1024)
    size_bytes: int = Field(gt=0, le=512 * 2**30)
    context_tokens: int = Field(ge=512, le=131072)
    runtime: str
    automatic_bundle: Literal["thin-v1", "pack-v1"] | None = None
    approval: Approval | None = None
    artifact: Artifact | None = None
    runtime_image: str | None = Field(default=None, min_length=1, max_length=256)
    classes: list[MODEL_ID] = Field(min_length=1, max_length=20)
    bundles: list[Literal["thin-v1", "pack-v1"]] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def validate_pins(self):
        if self.automatic_bundle and (not self.approval or self.automatic_bundle not in self.bundles):
            raise ValueError("Automatic dispatch requires approval and an enabled bundle")
        source = self.source_ref
        if self.artifact or (self.approval and self.approval.task != "chat"):
            # Reuse the reviewed publisher, revision and relative path grammar.
            if not source.endswith((".bin", ".onnx", ".safetensors", ".gguf")):
                raise ValueError("Use a pinned logical model file")
            source = source.rsplit(".", 1)[0] + ".gguf"
        if not source_ok(source):
            raise ValueError("Use a supported immutable model source")
        self.classes = ["agx-large" if c == "fyber-agx-orin-64gb" else c for c in self.classes]
        if any(self.runtime not in RUNNERS.get(c, set()) for c in self.classes):
            raise ValueError("Runner cannot execute on the selected hardware")
        if self.approval and len(self.classes) != 1:
            raise ValueError("Publication requires a single target class")
        if self.runtime in {"rkllm", "rknn", "qnn-v68", "ruhmi"} or self.artifact:
            if not self.artifact or self.classes != [self.artifact.target] or self.runtime != self.artifact.backend:
                raise ValueError("Compiled workload requires matching artifact")
        checked_image(self.runtime, self.runtime_image, self.approval.model_dump() if self.approval else None)
        if len(set(self.classes)) != len(self.classes) or len(set(self.bundles)) != len(self.bundles):
            raise ValueError("Classes and bundles must be unique")
        return self


class Selector(Strict):
    device_ids: list[UUID] = Field(default_factory=list, max_length=MAX_TARGETS)
    class_id: MODEL_ID | None = None

    @model_validator(mode="after")
    def single_selector(self):
        if bool(self.device_ids) == bool(self.class_id) or len(set(self.device_ids)) != len(self.device_ids):
            raise ValueError("Select one class or a unique set of host IDs")
        return self


class Benchmark(Strict):
    kind: Literal["benchmark"]
    revision_id: UUID
    bundle: Literal["thin-v1", "pack-v1"]
    interval_seconds: int | None = Field(default=None, ge=3600, le=90 * 86400)


class BlockModel(Strict):
    kind: Literal["model-block"]
    model_id: MODEL_ID
    blocked: bool


class Pause(Strict):
    kind: Literal["pause"]
    held: bool


class Software(Strict):
    kind: Literal["software"]
    command: SoftwareChange


class Retire(Strict):
    kind: Literal["retire"]


class Preview(Strict):
    selector: Selector
    action: Annotated[Benchmark | BlockModel | Pause | Software | Retire, Field(discriminator="kind")]


class Apply(Preview):
    request_id: UUID
    target_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class Scope:
    tenant: UUID
    network: str
    subject: str
    org: UUID | None


def reject_automation_fleet_access(request: Request) -> None:
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        raise HTTPException(403, "Fleet management requires a human session")
    secret = bearer_secret(request)
    if secret is None:
        raise HTTPException(401, "Sign in to manage the fleet")
    try:
        from controlplane_identity.security.api_key_exchange_jwt import (
            try_decode_api_key_session_jwt,
        )
    except Exception:
        return
    if try_decode_api_key_session_jwt(secret) is not None:
        raise HTTPException(403, "Fleet management requires a human session")


@asynccontextmanager
async def scoped(request: Request, role: Role) -> AsyncIterator:
    reject_automation_fleet_access(request)
    network = configured_network()
    if role == "admin":
        tenant, subject = network_admin(request)
        await require_current_network_operator(request, tenant, subject, network=network)
        async with transaction(tenant) as session:
            yield session, Scope(tenant, network, subject, None)
        return
    tenant, claims = principal(request, (BROWSER_CLIENT,))
    if claims.get("network_id") not in (None, network) or claims.get("scope_kind") == "network":
        raise HTTPException(403, "Use a host owner session for this network")
    async with transaction(tenant) as session:
        org = await owner(session, tenant, claims)
        yield session, Scope(tenant, network, claims["sub"], org)


def permit(scope: Scope, kind: str):
    if kind in {"benchmark"} and scope.org is not None:
        raise HTTPException(403, "Only the network admin can manage network benchmarks")
    if kind in {"model-block", "retire"} and scope.org is None:
        raise HTTPException(403, "Only the host owner can perform this action")


def plan_query(scope: Scope):
    return select(FleetPlan).where(FleetPlan.tenant_id == scope.tenant, FleetPlan.network == scope.network)


def target_query(scope: Scope):
    query = select(FleetTarget).where(FleetTarget.tenant_id == scope.tenant, FleetTarget.network == scope.network)
    if scope.org is not None:
        query = query.where(FleetTarget.owner_id == scope.org)
    return query


async def resolve_targets(session, scope: Scope, selector: Selector, *, lock=False):
    device = HypermeshDevice
    query = select(device).where(
        device.tenant_id == scope.tenant, device.role == "host",
        device.enrolled.is_(True), device.archived_at.is_(None),
    )
    if scope.org is not None:
        query = query.where(device.host_org_id == scope.org)
    if selector.device_ids:
        query = query.where(device.id.in_(selector.device_ids))
    else:
        query = query.where(device.class_id == selector.class_id)
    query = query.order_by(device.id).limit(MAX_TARGETS + 1)
    if lock:
        query = query.with_for_update()
    rows = (await session.scalars(query)).all()
    if selector.device_ids and len(rows) != len(selector.device_ids):
        raise HTTPException(404, "One or more hosts are unavailable in this scope")
    if len(rows) > MAX_TARGETS:
        raise HTTPException(422, "Use a smaller explicit host group")
    return rows


def describes(device):
    return {"device_id": str(device.id), "class_id": device.class_id, "host_name": device.host_name}


def selection_digest(rows, terms):
    return sha({"selection": [[str(row.id), str(row.host_org_id), row.class_id] for row in rows], "terms": terms})


async def model_revision(session, scope, revision_id):
    row = await session.scalar(plan_query(scope).where(FleetPlan.kind == "model", FleetPlan.id == revision_id))
    if row is None:
        raise HTTPException(404, "Model revision not found")
    return row.terms


def plan_view(row):
    return {"request_id": str(row.id), "kind": row.kind, "created_at": row.created_at, "terms": row.terms}


async def lock_request(session, scope, request_id):
    # Serialize retries before checking whether their request already committed.
    key = f"fleet:{scope.tenant}:{scope.network}:{request_id}"
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def idempotent_plan(session, scope, request_id, kind, terms):
    row = await session.scalar(plan_query(scope).where(FleetPlan.id == request_id))
    if row is not None:
        if row.owner_id != scope.org or row.subject != scope.subject:
            raise HTTPException(404, "Fleet request not found")
        if row.kind != kind or row.terms != terms:
            raise HTTPException(409, "Request ID already used with different parameters")
    return row


def new_plan(session, scope, request_id, kind, terms, now):
    row = FleetPlan(
        tenant_id=scope.tenant, network=scope.network, id=request_id, owner_id=scope.org,
        subject=scope.subject, kind=kind, terms=terms, created_at=now,
    )
    session.add(row)
    return row


async def model_preview(session, scope, body):
    query = select(HypermeshHardwareClass.class_id).where(
        HypermeshHardwareClass.tenant_id == scope.tenant,
        HypermeshHardwareClass.class_id.in_(body.classes),
    )
    known = set((await session.scalars(query)).all())
    if set(body.classes) != known or not known <= SUPPORTED_CLASSES:
        raise HTTPException(422, "Select configured classes supported by the benchmark runner")
    hosts = {}
    for key in sorted(known):
        hosts[key] = [describes(row) for row in await resolve_targets(session, scope, Selector(class_id=key))]
    return hosts


@router.post("/admin/models/preview")
async def preview_model(request: Request, body: ModelRevision):
    async with scoped(request, "admin") as (session, scope):
        return {"model": body, "affected_hosts": await model_preview(session, scope, body)}


@router.put("/admin/models")
async def put_model(request: Request, body: ModelRevision):
    async with scoped(request, "admin") as (session, scope):
        return plan_view(await register_model(session, scope, body))


async def register_model(session, scope, body):
    terms = body.model_dump(mode="json")
    if body.approval and body.approval.runtime_sha256 is None:
        terms["approval"].pop("runtime_sha256", None)
    if body.approval and "algorithm" not in body.approval.model_fields_set:
        terms["approval"].pop("algorithm", None)
    if not body.automatic_bundle:
        terms.pop("automatic_bundle", None)
    await lock_request(session, scope, body.revision_id)
    row = await idempotent_plan(session, scope, body.revision_id, "model", terms)
    if row is None:
        await model_preview(session, scope, body)
        await draft(session, scope.tenant, body)
        row = new_plan(session, scope, body.revision_id, "model", terms, datetime.now(UTC))
        if body.automatic_bundle:
            from hypermesh_service.fleet_reconciliation import ensure_plan
            await ensure_plan(session, row, body)
    elif body.automatic_bundle:
        from hypermesh_service.fleet_reconciliation import recover
        await recover(session, row)
    return row


@router.get("/admin/models/test-initial")
async def initial_candidates(request: Request):
    from hypermesh_service.initial_benchmarks import candidates, require_test
    async with scoped(request, "admin") as (_, scope):
        require_test(scope)
        return candidates()


@router.put("/admin/models/test-initial")
async def initial_revision(request: Request, body: ModelRevision):
    from hypermesh_service.initial_benchmarks import register_initial, require_test
    async with scoped(request, "admin") as (session, scope):
        require_test(scope)
        return await register_initial(session, scope, body)


@router.get("/admin/models")
async def models(request: Request, limit: Annotated[int, Field(ge=1, le=100)] = 50):
    async with scoped(request, "admin") as (session, scope):
        rows = await session.scalars(
            plan_query(scope).where(FleetPlan.kind == "model").order_by(FleetPlan.created_at.desc(), FleetPlan.id).limit(limit)
        )
        return [plan_view(row) for row in rows]


async def benchmark_model(session, scope, action):
    model = await model_revision(session, scope, action.revision_id)
    if action.bundle not in model["bundles"]:
        raise HTTPException(422, "Bundle is not configured for this model revision")
    return model


def preview_terms(body):
    return body.model_dump(mode="json", include={"selector", "action"})


@router.post("/{role}/actions/preview")
async def preview_action(request: Request, role: Role, body: Preview):
    async with scoped(request, role) as (session, scope):
        permit(scope, body.action.kind)
        rows = await resolve_targets(session, scope, body.selector)
        model = await benchmark_model(session, scope, body.action) if isinstance(body.action, Benchmark) else None
        return {
            "target_digest": selection_digest(rows, preview_terms(body)),
            "targets": [describes(row) | {
                "reason": "unsupported-model-class" if model and row.class_id not in model["classes"] else None,
            } for row in rows],
        }


async def close_superseded_sell_pause(session, tenant, device_id, now):
    pending = (await session.scalars(
        select(HypermeshJob).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.device_id == device_id,
            HypermeshJob.kind == "sell_pause", HypermeshJob.status == "pending",
        )
    )).all()
    for job in pending:
        job.status = "failed"
        job.completed_at = now
        job.dispatch_skip_reason = "sell request superseded by a newer request"


async def enqueue_fleet_sell_pause(session, scope, device, *, held: bool, now) -> HypermeshJob:
    until = None if held else now
    pending = (await session.scalars(
        select(HypermeshJob).where(
            HypermeshJob.tenant_id == scope.tenant, HypermeshJob.device_id == device.id,
            HypermeshJob.kind == "sell_pause", HypermeshJob.status == "pending",
        )
    )).all()
    keep = next((job for job in pending if job.until == until), None)
    if keep is None:
        await close_superseded_sell_pause(session, scope.tenant, device.id, now)
        keep = HypermeshJob(
            id=uuid4(), tenant_id=scope.tenant, device_id=device.id, kind="sell_pause",
            status="pending", created_at=now, until=until,
        )
        session.add(keep)
    elif len(pending) > 1:
        for job in pending:
            if job is not keep:
                job.status = "failed"
                job.completed_at = now
                job.dispatch_skip_reason = "sell request superseded by a newer request"
    return keep


async def apply_target(session, scope, plan, device, action, model, now):
    target = FleetTarget(
        tenant_id=scope.tenant, network=scope.network, plan_id=plan.id,
        device_id=device.id, owner_id=device.host_org_id, state="completed", updated_at=now,
    )
    if isinstance(action, Pause):
        job = await enqueue_fleet_sell_pause(session, scope, device, held=action.held, now=now)
        target.state, target.job_id = "queued", job.id
    elif isinstance(action, Software):
        command = SoftwareRequest(request_id=uuid5(plan.id, str(device.id)), **action.command.model_dump())
        try:
            await queue_software(session, scope.tenant, device.id, command)
        except HTTPException as exc:
            if exc.status_code not in {409, 422}:
                raise
            target.state, target.reason = "skipped", (
                "software-request-pending" if exc.status_code == 409 else "software-request-expired"
            )
        else:
            target.state, target.job_id = "queued", command.request_id
    elif isinstance(action, Benchmark):
        if device.class_id in model["classes"]:
            target.state, target.next_at = "queued", now
        else:
            target.state, target.reason = "skipped", "unsupported-model-class"
    elif isinstance(action, Retire):
        target.state = "queued"
    session.add(target)


async def retire_targets(request, scope, request_id):
    from hypermesh_service.deenroll import deenroll_device
    from hypermesh_service.interfaces.api.routes import _payment, _store

    guard = getattr(request.app.state, "database_guard", None)
    if guard is not None and guard.blocked:
        raise HTTPException(503, "Database guard blocks fleet retirement")
    async with transaction(scope.tenant) as session:
        ids = (await session.scalars(
            target_query(scope).with_only_columns(FleetTarget.device_id).where(
                FleetTarget.plan_id == request_id, FleetTarget.state.in_(("queued", "retryable")),
            )
        )).all()
    if not ids:
        return
    store = _store(request)
    for device_id in ids:
        device = store.devices_for(scope.tenant).get(device_id)
        state, reason = "completed", None
        if device is None or device.host_org_id != scope.org:
            state, reason = "skipped", "ownership-changed"
        else:
            try:
                await deenroll_device(
                    store, scope.tenant, device_id, payment=_payment(request),
                    actor=f"session:{scope.subject}", reason="fleet_retirement",
                )
            except HTTPException as exc:
                if exc.status_code != 503:
                    raise
                state, reason = "retryable", "retirement-awaits-reconciliation"
        async with transaction(scope.tenant) as session:
            target = await session.scalar(target_query(scope).where(
                FleetTarget.plan_id == request_id, FleetTarget.device_id == device_id,
            ).with_for_update())
            if target is not None and target.state != "completed":
                target.state, target.reason, target.updated_at = state, reason, datetime.now(UTC)


@router.put("/{role}/actions")
async def put_action(request: Request, role: Role, body: Apply):
    action, request_id = body.action, body.request_id
    async with scoped(request, role) as (session, scope):
        permit(scope, action.kind)
        now = datetime.now(UTC)
        await lock_request(session, scope, request_id)
        terms = preview_terms(body) | {"target_digest": body.target_digest}
        plan = await idempotent_plan(session, scope, request_id, action.kind, terms)
        if plan is None:
            rows = await resolve_targets(session, scope, body.selector, lock=True)
            if not rows or selection_digest(rows, preview_terms(body)) != body.target_digest:
                raise HTTPException(409, "Host selection changed; preview the action again")
            model = await benchmark_model(session, scope, action) if isinstance(action, Benchmark) else None
            plan = new_plan(session, scope, request_id, action.kind, terms, now)
            for device in rows:
                await apply_target(session, scope, plan, device, action, model, now)
    if isinstance(action, Retire):
        await retire_targets(request, scope, request_id)
    async with transaction(scope.tenant) as session:
        return await action_state(session, scope, request_id)


def benchmark_state(job, now):
    if job.completed_at is not None:
        return ("completed" if job.status == "passed" else "retryable",
                job.dispatch_skip_reason, job.completed_at)
    if job.until is not None and job.until <= now:
        return "retryable", "benchmark-assignment-expired", job.until
    return "running", None, None


def sell_pause_fleet_state(job, _now):
    if job.status == "pending":
        return "queued", None, None
    if job.status == "passed":
        return "completed", None, job.completed_at
    return "retryable", job.dispatch_skip_reason, job.completed_at


def target_view(target, job, software, now):
    state, reason, finished = target.state, target.reason, None
    if job is not None and target.state == "running":
        state, reason, finished = benchmark_state(job, now)
    elif job is not None and target.state == "queued" and job.kind == "sell_pause":
        state, reason, finished = sell_pause_fleet_state(job, now)
    if software is not None:
        state = {"pending": "queued", "applied": "completed", "failed": "retryable"}[software.status]
        reason, finished = software.reason, software.completed_at
    return {
        "device_id": str(target.device_id), "state": state, "reason": reason,
        "job_id": str(target.job_id) if target.job_id else None,
        "updated_at": target.updated_at,
        "measured_at": (job.certification_evidence or {}).get("measured_at") if job is not None else None,
        "measurement": job.certification_evidence if job is not None else None,
        "completed_at": finished,
    }


async def action_state(session, scope, request_id):
    row = await session.scalar(plan_query(scope).where(FleetPlan.id == request_id, FleetPlan.kind != "model"))
    if row is None:
        raise HTTPException(404, "Fleet request not found")
    query = target_query(scope).where(FleetTarget.plan_id == row.id)
    targets = (await session.scalars(query.order_by(FleetTarget.device_id))).all()
    if not targets and (scope.org is not None or not row.terms.get("automatic_class")):
        raise HTTPException(404, "Fleet request not found")
    ids = [target.job_id for target in targets if target.job_id is not None]
    jobs, commands = {}, {}
    if ids and row.kind in {"benchmark", "pause"}:
        jobs = {job.id: job for job in (await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id == scope.tenant, HypermeshJob.id.in_(ids),
        ))).all()}
    if ids and row.kind == "software":
        commands = {cmd.id: cmd for cmd in (await session.scalars(select(HypermeshSoftwareCommand).where(
            HypermeshSoftwareCommand.tenant_id == scope.tenant, HypermeshSoftwareCommand.id.in_(ids),
        ))).all()}
    view = plan_view(row)
    if scope.org is not None and row.owner_id != scope.org:
        # Network plans can include other organizations in their original selector.
        view["terms"] = {"action": row.terms["action"]}
    now = datetime.now(UTC)
    return view | {
        "cancelled_at": row.cancelled_at,
        "targets": [target_view(target, jobs.get(target.job_id), commands.get(target.job_id), now)
                    for target in targets],
    }


@router.get("/{role}/actions/{request_id}")
async def get_action(request: Request, role: Role, request_id: UUID):
    async with scoped(request, role) as (session, scope):
        return await action_state(session, scope, request_id)


@router.get("/{role}/actions")
async def actions(request: Request, role: Role, limit: Annotated[int, Field(ge=1, le=100)] = 50):
    async with scoped(request, role) as (session, scope):
        visible = target_query(scope).with_only_columns(FleetTarget.plan_id)
        rows = await session.scalars(
            plan_query(scope).where(
                FleetPlan.id.in_(visible) | (FleetPlan.terms["automatic_class"].as_string().is_not(None)
                                             if scope.org is None else False))
            .order_by(FleetPlan.created_at.desc(), FleetPlan.id).limit(limit)
        )
        return [{"request_id": str(row.id), "kind": row.kind, "created_at": row.created_at} for row in rows]

@router.put("/admin/actions/{request_id}/cancel")
async def cancel_benchmarks(request: Request, request_id: UUID):
    async with scoped(request, "admin") as (session, scope):
        await lock_request(session, scope, request_id)
        row = await session.scalar(plan_query(scope).where(
            FleetPlan.id == request_id, FleetPlan.kind == "benchmark",
        ).with_for_update())
        if row is None:
            raise HTTPException(404, "Benchmark plan not found")
        if row.cancelled_at is None:
            row.cancelled_at = datetime.now(UTC)
            waiting = update(FleetTarget).where(
                FleetTarget.tenant_id == scope.tenant, FleetTarget.network == scope.network,
                FleetTarget.plan_id == row.id, FleetTarget.state != "running",
            )
            await session.execute(waiting.where(FleetTarget.state == "queued").values(
                state="skipped", reason="cancelled", next_at=None, updated_at=row.cancelled_at,
            ))
            await session.execute(waiting.where(FleetTarget.next_at.is_not(None)).values(next_at=None))
        return {"request_id": str(row.id), "cancelled_at": row.cancelled_at}


@router.get("/{role}/actions/{request_id}/runs")
async def benchmark_history(request: Request, role: Role, request_id: UUID,
                            limit: Annotated[int, Field(ge=1, le=100)] = 50):
    async with scoped(request, role) as (session, scope):
        plan = await session.scalar(plan_query(scope).where(
            FleetPlan.id == request_id, FleetPlan.kind == "benchmark",
        ))
        targets = target_query(scope).with_only_columns(FleetTarget.device_id).where(FleetTarget.plan_id == request_id)
        if plan is None or await session.scalar(targets.limit(1)) is None:
            raise HTTPException(404, "Benchmark plan not found")
        jobs = await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id == scope.tenant, HypermeshJob.device_id.in_(targets),
            HypermeshJob.lab_binding["fleet_plan_id"].as_string() == str(plan.id),
            HypermeshJob.lab_binding["network"].as_string() == scope.network,
        ).order_by(HypermeshJob.created_at.desc(), HypermeshJob.id).limit(limit))
        now = datetime.now(UTC)
        return [benchmark_run_view(job, now) for job in jobs]


def benchmark_run_view(job, now):
    state, reason, completed = benchmark_state(job, now)
    return {
        "job_id": str(job.id), "device_id": str(job.device_id),
        "started_at": job.created_at, "completed_at": completed,
        "state": state, "reason": reason, "measurement": job.certification_evidence,
        "artifact": {key: job.lab_binding.get(key) for key in (
            "file_hash", "runtime", "image_digest", "context_tokens", "class_id",
            "hardware_shape_signature", "model_revision", "bundle",
        )},
    }


@router.get("/admin/automatic/{class_id}")
async def automatic_status(request: Request, class_id: str):
    from hypermesh_service.automatic_fleet import active_plans
    async with scoped(request, "admin") as (session, scope):
        if class_id not in SUPPORTED_CLASSES:
            return {"reason": "unsupported-class", "plans": []}
        plans = (await session.scalars(active_plans(scope.tenant, scope.network, class_id))).all()
        host = await session.scalar(select(HypermeshDevice.id).where(
            HypermeshDevice.tenant_id == scope.tenant, HypermeshDevice.role == "host",
            HypermeshDevice.class_id == class_id, HypermeshDevice.enrolled.is_(True),
            HypermeshDevice.archived_at.is_(None),
        ).limit(1))
        from hypermesh_service.models import HypermeshCatalogEntry as Catalog
        from hypermesh_service.fleet_reconciliation import approved_model, automatic_for
        entries = (await session.scalars(select(Catalog).where(
            Catalog.tenant_id == scope.tenant, Catalog.class_id == class_id, Catalog.origin == "seed",
        ).order_by(Catalog.catalog_id))).all()
        gaps = []
        for entry in entries:
            model = await session.get(FleetPlan, (scope.tenant, scope.network, entry.benchmark_revision)) if entry.benchmark_revision else None
            if not model or model.owner_id is not None or model.kind != "model":
                gap = "missing-approved-revision"
            elif not model.terms.get("automatic_bundle"):
                gap = "no-automatic-opt-in"
            elif not approved_model(model):
                gap = "invalid-approval-or-runtime"
            elif not any(p.terms["action"]["revision_id"] == str(model.id) for p in plans):
                gap = "cancelled" if await session.scalar(automatic_for(model).limit(1)) else "missing-plan"
            else:
                continue
            gaps.append({"model_id": entry.catalog_id, "reason": gap})
        reason = None if plans else "no-approved-automatic-revision"
        return {"reason": reason if host else "no-matching-host", "gaps": gaps,
                "plans": [{"request_id": p.id, "revision_id": p.terms["action"]["revision_id"]}
                          for p in plans]}


class AssignmentLookup(Strict):
    machine_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    tenant_id: UUID
    device_id: UUID
    job_id: UUID
    network: str = Field(min_length=1, max_length=254)
    environment: Literal["test", "production"]


@router.post("/verifier/assignment")
async def verifier_assignment(request: Request, body: AssignmentLookup):
    from hypermesh_service.verifier_assignment import lookup
    return await lookup(request, body)
