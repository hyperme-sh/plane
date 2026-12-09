"""Hostile metadata, immutable scan binding and streamed integrity behavior."""

import base64
import hashlib
import json
import struct
from types import SimpleNamespace

import pytest
from hypermesh_service.private_models.inspection import (
    InspectionRejected,
    hash_and_inspect,
    inspect_gguf,
)
from hypermesh_service.private_models.scan_contracts import scan_state
from hypermesh_service.private_models.worker import decode_events


def gguf_string(value):
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def gguf(metadata=None):
    values = metadata or [
        ("general.architecture", 8, "llama"),
        ("tokenizer.ggml.model", 8, "llama"),
        ("tokenizer.ggml.tokens", 9, ["token"]),
        ("llama.context_length", 4, 4096),
        ("tokenizer.chat_template", 8, "{{ prompt }}"),
    ]
    data = b"GGUF" + struct.pack("<IQQ", 3, 1, len(values))
    for key, kind, value in values:
        data += gguf_string(key) + struct.pack("<I", kind)
        if kind == 9:
            data += struct.pack("<IQ", 8, len(value)) + b"".join(
                gguf_string(item) for item in value
            )
        else:
            data += gguf_string(value) if kind == 8 else struct.pack("<I", value)
    data += gguf_string("test.weight") + struct.pack("<IQIQ", 1, 1, 0, 0)
    data += bytes((-len(data)) % 32)
    return data + struct.pack("<f", 1.0)


def test_detection_reports_interface_without_claiming_execution_or_certification():
    result = inspect_gguf(gguf())
    assert result["architecture"] == "llama"
    assert result["interfaces"] == ["completion", "chat"]
    assert result["runtime_validation"] == "required"
    assert result["evidence"] == "static_metadata"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x80\x04pickle",
        b"GGUF",
        b"GGUF" + struct.pack("<IQQ", 99, 1, 0),
        b"GGUF" + struct.pack("<IQQ", 3, 1, 2**64 - 1),
        b"GGUF" + struct.pack("<IQQQ", 3, 1, 1, 2**64 - 1),
        b"GGUF"
        + struct.pack("<IQQ", 3, 1, 1)
        + gguf_string("key")
        + struct.pack("<IIQ", 9, 9, 1),
    ],
)
def test_malformed_or_unbounded_metadata_is_rejected(data):
    with pytest.raises(InspectionRejected):
        inspect_gguf(data)


def test_duplicate_metadata_cannot_shadow_architecture():
    with pytest.raises(InspectionRejected, match="invalid_metadata_key"):
        inspect_gguf(
            gguf(
                [
                    ("general.architecture", 8, "llama"),
                    ("general.architecture", 8, "other"),
                ]
            )
        )


@pytest.mark.parametrize("adjustment", [-1, 1])
async def test_streamed_size_is_enforced_in_both_directions(adjustment):
    data = gguf()

    async def chunks():
        for byte in data:
            yield bytes([byte])

    with pytest.raises(InspectionRejected, match="size_"):
        await hash_and_inspect(
            chunks(),
            size_bytes=len(data) + adjustment,
            expected_sha256=hashlib.sha256(data).hexdigest(),
        )


async def test_all_bytes_are_hashed_and_claimed_hash_is_not_evidence():
    data = gguf() + b"weight data"

    async def chunks():
        yield data[:10]
        yield data[10:]

    result = await hash_and_inspect(
        chunks(), size_bytes=len(data), expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    with pytest.raises(InspectionRejected, match="hash_mismatch"):
        await hash_and_inspect(chunks(), size_bytes=len(data), expected_sha256="a" * 64)


def test_all_sealed_files_need_clean_matching_etag_and_hash():
    row = SimpleNamespace(
        state="sealed",
        sealed_files=[
            {
                "finished_at": "2026-10-09T00:00:00+00:00",
                "blob_path": "file",
                "etag": '"v2"',
                "expected_sha256": "a" * 64,
            }
        ],
        scan_evidence=[
            {
                "finished_at": "2026-10-09T00:00:00+00:00",
                "blob_path": "file",
                "etag": "v1",
                "result": "No threats found",
                "sha256": "a" * 64,
            }
        ],
    )
    assert scan_state(row) == "pending"
    row.scan_evidence.append(
        {
            "finished_at": "2026-10-09T00:00:00+00:00",
            "blob_path": "file",
            "etag": "v2",
            "result": "No threats found",
            "sha256": "b" * 64,
        }
    )
    assert scan_state(row) == "error"
    row.scan_evidence.append(
        {
            "finished_at": "2026-10-09T00:00:00+00:00",
            "blob_path": "file",
            "etag": "v2",
            "result": "No threats found",
            "sha256": "a" * 64,
        }
    )
    row.scan_evidence[-1]["finished_at"] = "2026-10-09T00:01:00+00:00"
    assert scan_state(row) == "clean"
    row.scan_evidence.append(
        {
            "finished_at": "2026-10-09T00:00:00+00:00",
            "blob_path": "file",
            "etag": "v2",
            "result": "Malicious",
            "sha256": "a" * 64,
        }
    )
    assert scan_state(row) == "blocked"
    row.scan_evidence.append(
        {
            "finished_at": "2026-10-09T00:00:00+00:00",
            "blob_path": "file",
            "etag": "v2",
            "result": "No threats found",
            "sha256": "a" * 64,
        }
    )
    assert scan_state(row) == "blocked"


def test_later_scan_error_closes_gate_even_when_delivered_before_old_clean():
    row = SimpleNamespace(
        state="sealed",
        sealed_files=[{"blob_path": "file", "etag": "v1", "expected_sha256": "a" * 64}],
        scan_evidence=[
            {
                "blob_path": "file",
                "etag": "v1",
                "result": "Error",
                "finished_at": "2026-10-09T01:00:00+00:00",
            },
            {
                "blob_path": "file",
                "etag": "v1",
                "result": "No threats found",
                "sha256": "a" * 64,
                "finished_at": "2026-10-09T00:00:00+00:00",
            },
        ],
    )
    assert scan_state(row) == "error"


def test_invalid_queue_messages_are_bounded_and_never_executed():
    for data in (
        "x" * 100000,
        "not-json",
        json.dumps([]),
        base64.b64encode(b"pickle").decode(),
    ):
        with pytest.raises(ValueError):
            decode_events(data)


@pytest.mark.parametrize("change", ["truncated", "offset", "dimensions", "type"])
def test_tensor_layout_must_fit_the_sealed_file(change):
    data = bytearray(gguf())
    descriptor = data.index(b"test.weight") + len(b"test.weight")
    if change == "truncated":
        data = data[:-1]
    elif change == "offset":
        struct.pack_into("<Q", data, descriptor + 16, 2**63)
    elif change == "dimensions":
        struct.pack_into("<Q", data, descriptor + 4, 2**63)
    else:
        struct.pack_into("<I", data, descriptor + 12, 99)
    with pytest.raises(InspectionRejected):
        inspect_gguf(bytes(data))


def test_standard_hyphenated_gguf_architecture_is_detected():
    result = inspect_gguf(
        gguf(
            [
                ("general.architecture", 8, "nomic-bert"),
                ("tokenizer.ggml.model", 8, "bert"),
                ("tokenizer.ggml.tokens", 9, ["token"]),
                ("nomic-bert.context_length", 4, 4096),
            ]
        )
    )
    assert result["architecture"] == "nomic-bert"
