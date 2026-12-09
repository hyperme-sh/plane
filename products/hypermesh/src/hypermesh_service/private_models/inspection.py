"""Bounded GGUF metadata inspection; bytes are data, never imported or executed."""

import hashlib
import io
import math
import re
import struct
from collections.abc import AsyncIterable
from itertools import pairwise

HEADER_LIMIT = 8 * 1024 * 1024
MAX_STRING = 1024 * 1024
MAX_METADATA = 65536
MAX_ARRAY = 1_000_000
# Elements per block and bytes per block, from ggml-common.h. Unknown layouts
# require their own adapter tests before admission, even if a runtime knows them.
TENSOR_LAYOUTS = {
    0: (1, 4),
    1: (1, 2),
    2: (32, 18),
    3: (32, 20),
    6: (32, 22),
    7: (32, 24),
    8: (32, 34),
    10: (256, 84),
    11: (256, 110),
    12: (256, 144),
    13: (256, 176),
    14: (256, 210),
    30: (1, 2),
}


class InspectionRejected(ValueError):
    """A stable reason without file bytes, credentials or parser exception text."""


class GGUFReader:
    def __init__(self, prefix: bytes):
        self.source = io.BytesIO(prefix)
        self.steps = 0

    def read(self, size):
        if size < 0 or size > HEADER_LIMIT:
            raise InspectionRejected("metadata_limit")
        data = self.source.read(size)
        if len(data) != size:
            raise InspectionRejected("truncated_or_oversize_metadata")
        return data

    def number(self, fmt):
        return struct.unpack("<" + fmt, self.read(struct.calcsize(fmt)))[0]

    def string(self):
        size = self.number("Q")
        if size > MAX_STRING:
            raise InspectionRejected("metadata_string_limit")
        try:
            return self.read(size).decode("utf-8")
        except UnicodeDecodeError:
            raise InspectionRejected("invalid_metadata_encoding") from None

    def value(self, kind, *, array=False):
        self.steps += 1
        if self.steps > MAX_ARRAY:
            raise InspectionRejected("metadata_work_limit")
        formats = {
            0: "B",
            1: "b",
            2: "H",
            3: "h",
            4: "I",
            5: "i",
            6: "f",
            10: "Q",
            11: "q",
            12: "d",
        }
        if kind == 7:
            value = self.number("B")
            if value not in (0, 1):
                raise InspectionRejected("invalid_boolean")
            return bool(value)
        if kind in formats:
            return self.number(formats[kind])
        if kind == 8:
            return self.string()
        if kind == 9 and not array:
            element, count = self.number("I"), self.number("Q")
            if count > MAX_ARRAY or element == 9:
                raise InspectionRejected("metadata_array_limit")
            for _ in range(count):
                self.value(element, array=True)
            return {"count": count, "element_type": element}
        raise InspectionRejected("unknown_metadata_type")


def inspect_gguf(prefix: bytes, *, size_bytes: int | None = None) -> dict:
    if prefix[:4] != b"GGUF":
        raise InspectionRejected("unsupported_format")
    reader = GGUFReader(prefix[:HEADER_LIMIT])
    reader.read(4)
    version = reader.number("I")
    if version not in (2, 3):
        raise InspectionRejected("unsupported_gguf_version")
    tensors, count = reader.number("Q"), reader.number("Q")
    if not 0 < tensors <= 65536 or count > MAX_METADATA:
        raise InspectionRejected("gguf_count_limit")
    metadata = {}
    seen = set()
    for _ in range(count):
        key = reader.string()
        if (
            key in seen
            or len(key) > 256
            or not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", key)
        ):
            raise InspectionRejected("invalid_metadata_key")
        seen.add(key)
        value = reader.value(reader.number("I"))
        # Keep only bounded useful metadata; token arrays are scanned and discarded.
        if key in (
            "general.architecture",
            "general.file_type",
            "general.alignment",
            "general.quantization_version",
            "general.license",
            "split.count",
            "tokenizer.ggml.tokens",
            "tokenizer.ggml.model",
            "tokenizer.chat_template",
        ) or key.endswith(".context_length"):
            metadata[key] = value
    architecture = metadata.get("general.architecture")
    if not isinstance(architecture, str) or not re.fullmatch(
        r"[a-z0-9_-]{1,64}", architecture
    ):
        raise InspectionRejected("missing_architecture")
    tokenizer = metadata.get("tokenizer.ggml.model")
    if not isinstance(tokenizer, str) or not tokenizer or len(tokenizer) > 64:
        raise InspectionRejected("missing_tokenizer")
    context = metadata.get(f"{architecture}.context_length")
    if type(context) is not int or not 0 < context <= 16_777_216:
        raise InspectionRejected("invalid_context_length")
    quantization = metadata.get("general.file_type")
    if quantization is not None and (
        type(quantization) is not int or not 0 <= quantization <= 1024
    ):
        raise InspectionRejected("invalid_quantization")
    license_metadata = metadata.get("general.license")
    if license_metadata is not None and (
        not isinstance(license_metadata, str) or len(license_metadata) > 512
    ):
        raise InspectionRejected("invalid_license_metadata")
    template = metadata.get("tokenizer.chat_template")
    if template is not None and not isinstance(template, str):
        raise InspectionRejected("invalid_chat_template")
    tokens = metadata.get("tokenizer.ggml.tokens")
    if (
        not isinstance(tokens, dict)
        or tokens["element_type"] != 8
        or not tokens["count"]
    ):
        raise InspectionRejected("missing_tokenizer_vocabulary")
    if metadata.get("split.count", 1) != 1:
        raise InspectionRejected("split_gguf_not_supported")
    alignment = metadata.get("general.alignment", 32)
    if type(alignment) is not int or alignment < 8 or alignment > 4096 or alignment % 8:
        raise InspectionRejected("invalid_tensor_alignment")
    regions, names, types = [], set(), set()
    parameters = 0
    for _ in range(tensors):
        name = reader.string()
        if not name or len(name.encode()) > 64 or name in names or "\x00" in name:
            raise InspectionRejected("invalid_tensor_name")
        names.add(name)
        rank = reader.number("I")
        if not 1 <= rank <= 4:
            raise InspectionRejected("invalid_tensor_rank")
        dims = [reader.number("Q") for _ in range(rank)]
        if any(d == 0 for d in dims):
            raise InspectionRejected("invalid_tensor_dimensions")
        elements = math.prod(dims)
        if elements > 50_000_000_000:
            raise InspectionRejected("tensor_size_limit")
        kind, offset = reader.number("I"), reader.number("Q")
        if kind not in TENSOR_LAYOUTS:
            raise InspectionRejected("unsupported_tensor_layout")
        block, width = TENSOR_LAYOUTS[kind]
        if dims[0] % block or offset % alignment:
            raise InspectionRejected("invalid_tensor_layout")
        regions.append((offset, offset + elements // block * width))
        types.add(kind)
        parameters += elements
    if (
        any(kind not in (0, 1, 30) for kind in types)
        and type(metadata.get("general.quantization_version")) is not int
    ):
        raise InspectionRejected("missing_quantization_version")
    regions.sort()
    if any(start < previous_end for (_, previous_end), (start, _) in pairwise(regions)):
        raise InspectionRejected("overlapping_tensors")
    header_end = reader.source.tell()
    data_start = (header_end + alignment - 1) // alignment * alignment
    file_size = len(prefix) if size_bytes is None else size_bytes
    if data_start + regions[-1][1] > file_size:
        raise InspectionRejected("tensor_data_out_of_bounds")
    return {
        "format": "gguf",
        "architecture": architecture,
        "interfaces": ["completion", "chat"]
        if metadata.get("tokenizer.chat_template")
        else ["completion"],
        "context_length": context,
        "quantization": metadata.get("general.file_type"),
        "tokenizer": tokenizer,
        "tensor_count": tensors,
        "tensor_types": sorted(types),
        "parameter_count": parameters,
        "weights_bytes": sum(end - start for start, end in regions),
        "license_metadata": metadata.get("general.license"),
        "evidence": "static_metadata",
        "runtime_validation": "required",
    }


async def hash_and_inspect(
    chunks: AsyncIterable[bytes], *, size_bytes: int, expected_sha256: str
) -> dict:
    digest = hashlib.sha256()
    prefix = bytearray()
    measured = 0
    async for chunk in chunks:
        measured += len(chunk)
        if measured > size_bytes:
            raise InspectionRejected("size_exceeded")
        digest.update(chunk)
        if len(prefix) < HEADER_LIMIT:
            prefix.extend(chunk[: HEADER_LIMIT - len(prefix)])
    if measured != size_bytes:
        raise InspectionRejected("size_mismatch")
    sha = digest.hexdigest()
    if sha != expected_sha256:
        raise InspectionRejected("hash_mismatch")
    return {
        "size_bytes": measured,
        "sha256": sha,
        "detected": inspect_gguf(bytes(prefix), size_bytes=measured),
    }
