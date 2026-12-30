"""Class-specific fleet benchmark contracts. Model revisions live in FleetPlan.terms."""
import json
import re
import os
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from hypermesh_service.runtime_images import runtime_image


JETSON = {"agx-large", "nx-volume", "thor"}
HALO = {"amd-ryzen-ai-max-395", "amd-ryzen-ai-max-495"}
APPLE = {"apple-silicon", "darwin-arm64-lab"}
CPU = {"radxa-rock-5", "radxa-orion-o6n", "renesas-rz-v2h"}
ACCELERATORS = {
    "radxa-rock-5-itx-plus": {"rkllm", "rknn"},
    "radxa-dragon-q8b": {"qnn-v68"},
    "renesas-rz-v2h": {"ruhmi"},
}
RUNNERS = {
    **{key: {"nvidia"} for key in JETSON},
    **{key: {"vulkan", "rocm", "cpu"} for key in HALO},
    **{key: {"metal"} for key in APPLE},
    **{key: {"cpu"} for key in CPU},
    **{f"{key}-{size}gb": runners | {"cpu"} for key, runners in ACCELERATORS.items()
       for size in (16, 32) if size == 16 or key != "renesas-rz-v2h"},
}
FLEET_ONLY = frozenset(RUNNERS) - {"agx-large", "nx-volume"}
BACKEND = {"nvidia": "cuda-jetson", "vulkan": "llama-cpp-vulkan"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Artifact(Strict):
    target: str
    backend: Literal["rkllm", "rknn", "qnn-v68", "ruhmi"]
    compiler_version: str = Field(min_length=1, max_length=64)
    runtime_version: str = Field(min_length=1, max_length=64)
    soc_id: int | None = None
    files: dict[str, str] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check(self):
        import re
        suffix = {"rkllm": ".rkllm", "rknn": ".rknn", "qnn-v68": ".bin"}.get(self.backend)
        if self.backend not in RUNNERS.get(self.target, set()):
            raise ValueError("Compiled target differs from backend")
        if self.backend == "rkllm" and not all(re.fullmatch(r"2\.0(?:\.\d+)?", version)
                for version in (self.compiler_version, self.runtime_version)):
            raise ValueError("RKLLM 2.0 required")
        if self.backend == "qnn-v68" and self.soc_id != 37:
            raise ValueError("Hexagon v68 requires SoC 37")
        for name, digest in self.files.items():
            if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", name)
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                    or (suffix and not name.endswith(suffix))
                    or (not suffix and name != "mera.plan" and not name.startswith(("deploy.", "model.")))):
                raise ValueError("Invalid derived artifact file or digest")
        return self


def verifier_key(algorithm, encoded):
    if not isinstance(encoded, str) or not re.fullmatch("[a-f0-9]+", encoded):
        raise ValueError("Invalid verifier encoding")
    if algorithm == "Ed25519" and len(encoded) == 64:
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(encoded))
    if algorithm == "ES384" and len(encoded) == 194 and encoded.startswith("04"):
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), bytes.fromhex(encoded))
    raise ValueError("Invalid verifier key for algorithm")


class Approval(Strict):
    @model_serializer(mode="wrap")
    def serialize_approval(self, handler):
        # Registration, inventory, and assignment must see identical terms.
        data = handler(self)
        if self.runtime_sha256 is None:
            data.pop("runtime_sha256", None)
        return data

    algorithm: Literal["Ed25519", "ES384"] = "Ed25519"
    verifier_public_key: str = Field(max_length=194)

    @model_validator(mode="after")
    def validate_verifier(self):
        verifier_key(self.algorithm, self.verifier_public_key)
        pin = os.getenv(f"PLANE_FLEET_{self.algorithm.upper()}_PUBLIC_KEY")
        if pin is not None and pin != self.verifier_public_key:
            raise ValueError("Verifier does not match this environment")
        return self

    runner_version: str = Field(min_length=1, max_length=64)
    runtime_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    min_sample_ms: int = Field(gt=0)
    min_rate: float = Field(gt=0)
    task: Literal["chat", "vision", "speech", "embedding"]


class Measurement(Strict):
    revision_id: str = Field(max_length=36)
    file_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    runner_version: str = Field(min_length=1, max_length=64)
    runtime_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    backend: str = Field(min_length=1, max_length=64)
    metric: Literal["tokens_per_second", "frames_per_second", "audio_seconds_per_second", "embeddings_per_second"]
    rate: float = Field(gt=0)
    samples: int = Field(gt=0)
    passed: bool
    stub: bool
    algorithm: Literal["Ed25519", "ES384"] | None = None
    signature: str | None = Field(default=None, pattern=r"^(?:[a-f0-9]{128}|[a-f0-9]{192})$")
    artifact: Artifact | None = None
    collector_commit: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")


def checked_image(runtime, image, approval):
    if runtime == "metal":
        from hypermesh_service.native_certification import runtime_policy
        if image or not approval:
            raise ValueError("Metal requires an approval without a container image")
        if "runtime_sha256" not in approval:
            if approval.get("runner_version") != "host-fleet-metal-decode-v1":
                raise ValueError("Expected the signed Metal fleet runner")
            return None
        if approval["runtime_sha256"] != runtime_policy().runtime_sha256:
            raise ValueError("Native Metal requires reviewed executable identity")
        return None
    from hypermesh_service.experimental_classes import experimental_enrollment_enabled
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
    if approval and "runtime_sha256" not in approval:
        channels = {"nvidia": SEEDED_LLAMA_RUNTIME, "vulkan": SEEDED_LLAMA_RUNTIME + "-vulkan"}
        if runtime not in channels or image != channels[runtime]:
            raise ValueError("Expected the signed runtime channel for this backend")
    if approval and runtime == "nvidia" and experimental_enrollment_enabled() and image != SEEDED_LLAMA_RUNTIME:
        raise ValueError("TEST Jetson requires the signed latest channel")
    if not image:
        raise ValueError("Container runner requires a runtime image")
    return runtime_image(image)


def signed_measurement(job, evidence):
    """Canonical payload for the independent benchmark verifier."""
    data = dict(evidence["measurement"])
    data.pop("signature", None)
    if data.get("algorithm") is None:
        data.pop("algorithm", None)  # Preserve the original v1 bytes.
    document = {
        "purpose": "plane-fleet-benchmark-v1",
        "tenant_id": str(job.tenant_id), "device_id": str(job.device_id), "job_id": str(job.id),
        "environment_hash": job.environment_hash, "class_id": job.lab_binding["class_id"],
        "catalog_id": job.catalog_id, "suite_id": job.suite_id,
        "runtime": job.runtime, "image_ref": job.image_ref,
        "sample_ms": evidence["sample_ms"], "sustained": evidence["sustained"],
        "measurement": data,
    }
    return json.dumps(document, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":")).encode("ascii")


def verified(job, evidence, policy):
    if not isinstance(policy, dict) or not isinstance(evidence, dict):
        return False
    algorithm = policy.get("algorithm", "Ed25519")
    sample = evidence.get("measurement")
    if not isinstance(sample, dict) or sample.get("algorithm") not in (None, algorithm):
        return False
    signature = sample.get("signature")
    if not isinstance(signature, str) or not re.fullmatch("[a-f0-9]{128}|[a-f0-9]{192}", signature):
        return False
    try:
        key = verifier_key(algorithm, policy.get("verifier_public_key"))
        raw = bytes.fromhex(signature)
        payload = signed_measurement(job, evidence)
        if algorithm == "ES384":
            if len(raw) != 96:
                return False
            der = utils.encode_dss_signature(int.from_bytes(raw[:48], "big"), int.from_bytes(raw[48:], "big"))
            key.verify(der, payload, ec.ECDSA(hashes.SHA384()))
        else:
            key.verify(raw, payload)
    except (InvalidSignature, ValueError, TypeError, KeyError):
        return False
    return True


def qualifies(job, evidence):
    binding = job.lab_binding
    policy = binding.get("approval")
    data = evidence.get("measurement")
    if not policy or not data or not evidence.get("sustained") or evidence.get("image_hash") != job.file_hash:
        return False
    if not verified(job, evidence, policy):
        return False
    metric = {"chat": "tokens_per_second", "vision": "frames_per_second",
              "speech": "audio_seconds_per_second", "embedding": "embeddings_per_second"}
    try:
        if job.runtime == "metal":
            from hypermesh_service.native_certification import runtime_policy
            if not data.get("collector_commit") or (
                    "runtime_sha256" in policy and data["collector_commit"] != runtime_policy().collector_commit):
                return False
        checked_image(job.runtime, job.image_ref, policy)
    except (HTTPException, ValueError):
        return False
    return (data["passed"] and not data["stub"] and data["revision_id"] == binding["model_revision"]
            and data["file_hash"] == job.file_hash and data["artifact"] == binding.get("artifact")
            and data["backend"] == binding["backend"] and data["metric"] == metric[policy["task"]]
            and data["runner_version"] == policy["runner_version"]
            and ("runtime_sha256" not in policy or data["runtime_sha256"] == policy["runtime_sha256"])
            and evidence["sample_ms"] >= policy["min_sample_ms"] and data["rate"] >= policy["min_rate"]
            and (policy["task"] != "chat" or data["rate"] == evidence["decode_tok_s"]))


async def lock_catalog(session, tenant, key):
    from sqlalchemy import text
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"benchmark-catalog:{tenant}:{key}"})


async def draft(session, tenant, model):
    """Reserve a single class-scoped ID. A fleet revision cannot replace an upload."""
    from sqlalchemy import select
    from hypermesh_service.models import HypermeshCatalogEntry as Catalog
    from hypermesh_service.experimental_classes import HALO_VULKAN_CATALOG

    if not model.approval:
        return
    if model.classes == ["darwin-arm64-lab"]:
        raise HTTPException(409, "Use a production hardware class for catalog publication")
    key = model.model_id
    await lock_catalog(session, tenant, key)
    row = await session.scalar(select(Catalog).where(
        Catalog.tenant_id == tenant, Catalog.catalog_id == key).with_for_update())
    if key == HALO_VULKAN_CATALOG or (row and (
            row.origin != "seed" or row.admission_id or row.class_id != model.classes[0])):
        raise HTTPException(409, "Use a separate benchmark catalog ID for this class")
    if not row:
        from uuid import uuid5
        row = Catalog(id=uuid5(tenant, key), tenant_id=tenant, class_id=model.classes[0], catalog_id=key,
                      artifact_name=model.title, per_1k_token_cents=0, loaded_hour_min_cents=0,
                      origin="seed")
        session.add(row)
    row.file_hash, row.size_bytes = model.file_hash, model.size_bytes
    row.onboarding_source_ref, row.runtime = model.source_ref, model.runtime
    row.image_ref, row.advertised_context = model.runtime_image, model.context_tokens
    row.format = model.artifact.backend if model.artifact else model.source_ref.rsplit(".", 1)[1]
    row.benchmark_revision = model.revision_id
    row.benchmark_envelope = None
    row.certified, row.tokens_per_sec = False, None


def publish(session, job):
    """Only the winning job transaction can publish its current catalog revision."""
    from sqlalchemy import update
    from uuid import UUID
    from hypermesh_service.models import HypermeshCatalogEntry as Catalog, HypermeshDevice as Device
    from sqlalchemy import select

    binding = job.lab_binding or {}
    if job.status != "passed" or not binding.get("fleet_plan_id") or not binding.get("approval"):
        return
    evidence = job.certification_evidence or {}
    if not qualifies(job, evidence) or job.image_hash != job.file_hash:
        return
    from hypermesh_service.models import HypermeshLabHostDesignation as Designation

    # Read the latest receipt first. Filtering before ordering would resurrect a revoked lab.
    authority = session.scalar(select(Designation).where(
        Designation.tenant_id == job.tenant_id, Designation.device_id == job.device_id,
    ).order_by(Designation.sequence.desc()).limit(1))
    if not authority or not authority.lab or authority.created_at > job.created_at:
        return
    current = select(Device.id).where(
        Device.id == job.device_id, Device.tenant_id == job.tenant_id, Device.enrolled.is_(True),
        Device.archived_at.is_(None), Device.lab.is_(True), Device.class_id == binding["class_id"],
        Device.host_org_id == UUID(binding["owner_id"]),
        Device.observed_environment_hash == job.environment_hash,
        Device.hardware_shape_signature == binding["hardware_shape_signature"]).exists()
    sample = evidence["measurement"]
    envelope = {key: sample[key] for key in ("backend", "runner_version", "runtime_sha256", "metric",
                                             "rate", "samples", "collector_commit")}
    envelope.update(sample_ms=evidence["sample_ms"], measured_at=evidence["measured_at"])
    # Only a verified job can mark the observed executable as channel evidence.
    if job.runtime == "metal" and "runtime_sha256" not in binding["approval"]:
        envelope["metal_channel"] = True
    published = session.execute(update(Catalog).where(
        current, Catalog.tenant_id == job.tenant_id, Catalog.catalog_id == job.catalog_id,
        Catalog.benchmark_revision == UUID(binding["model_revision"]),
        Catalog.class_id == binding["class_id"], Catalog.runtime == job.runtime,
        Catalog.image_ref == job.image_ref, Catalog.file_hash == job.file_hash,
        Catalog.size_bytes == job.size_bytes, Catalog.onboarding_source_ref == job.source_ref,
        Catalog.admission_id.is_(None), Catalog.origin == "seed",
    ).values(certified=True, tokens_per_sec=evidence["decode_tok_s"], benchmark_envelope=envelope))
    if (os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test" and binding.get("automatic")
            and published.rowcount == 1):
        from hypermesh_service.managed_lab_fixture import save_published_scorecard
        save_published_scorecard(session, job)


# hypermesh-bench models/agx64-batch12.yaml at 7019292, in addition to the three
# existing pack and Llama seeds. Mutable upstream URLs are not dispatch pins.
AGX_DRAFTS = (
    ("llama-3.2-3b-q4", "Q4_K_M", "sha256:6c1a2b41161032677be168d354123594c0e6e67d2b9227c84f296ad037c728ff", 2019377696),
    ("phi-3.5-mini-q4", "Q4_K_M", "sha256:e4165e3a71af97f1b4820da61079826d8752a2088e313af0c7d346796c38eff5", 2393232672),
    ("qwen-2.5-7b-q4", "Q4_K_M", "sha256:65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423", 4683074240),
    ("llama-3.1-8b-q8", "Q8_0", "sha256:9da71c45c90a821809821244d4971e5e5dfad7eb091f0b8ff0546392393b6283", 8540775840),
    ("gemma-2-9b-q4", "Q4_K_M", "sha256:13b2a7b4115bbd0900162edcebe476da1ba1fc24e718e8b40d32f6e300f56dfe", 5761057728),
    ("mistral-nemo-12b-q4", "Q4_K_M", "sha256:7c1a10d202d8788dbe5628dc962254d10654c853cae6aaeca0618f05490d4a46", 7477208192),
    ("phi-4-14b-q4", "Q4_K_M", "sha256:009aba717c09d4a35890c7d35eb59d54e1dba884c7c526e7197d9c13ab5911d9", 9053114816),
    ("qwen-2.5-14b-q4", "Q4_K_M", "sha256:e47ad95dad6ff848b431053b375adb5d39321290ea2c638682577dafca87c008", 8988110976),
    ("gemma-2-27b-q4", "Q4_K_M", "sha256:503a87ab47c9e7fb27545ec8592b4dc4493538bd47b397ceb3197e10a0370d23", 16645381632),
)
