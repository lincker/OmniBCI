"""Versioned data-only binary framing for bounded acquisition preview snapshots."""
import json
import re
import struct

import numpy as np

from omnibci.application.acquisition_preview import (
    MAX_FRAME_BYTES,
    MAX_ROWS,
    MAX_SAMPLES,
    MAX_VALUES,
)
from omnibci.infrastructure.storage import strict_json_loads

_FRAME_MAGIC = b"OBP\x01"
_PREFIX = struct.Struct(">4sI")
_WIRE_DTYPE_RE = re.compile(r"\|[biu]1|[<>][iuf][248]")
_PUBLIC_HEADER_FIELDS = (
    "capture_id",
    "generation",
    "acquisition_revision",
    "engine_revision",
    "connection_id",
    "source_id",
    "sequence_id",
    "timestamp_ns",
    "original_shape",
    "dtype",
    "row_indices",
    "sample_start",
    "sample_count",
    "trigger_row_index",
    "descriptor",
)


def _validated_wire_dtype(wire_dtype: object) -> np.dtype:
    if not isinstance(wire_dtype, str) or not _WIRE_DTYPE_RE.fullmatch(wire_dtype):
        raise ValueError(f"Unsupported preview wire dtype: {wire_dtype!r}")
    dtype = np.dtype(wire_dtype)
    if dtype.kind not in "biuf" or dtype.itemsize > 8:
        raise ValueError(f"Unsupported preview dtype: {wire_dtype!r}")
    return dtype


def encode_preview_frame(frame: dict) -> bytes:
    """Serialize a preview frame dictionary with a compact JSON header and raw array bytes."""
    values = frame["values"]
    if not isinstance(values, np.ndarray) or values.ndim != 2:
        raise ValueError("Preview values must be a 2D numpy ndarray")
    if values.dtype.kind not in "biuf" or values.dtype.itemsize > 8:
        raise ValueError("Unsupported preview array dtype")
    contiguous = np.ascontiguousarray(values)
    wire_dtype = contiguous.dtype.str
    _validated_wire_dtype(wire_dtype)

    header = {name: frame.get(name) for name in _PUBLIC_HEADER_FIELDS}
    header["wire_dtype"] = wire_dtype
    header_bytes = json.dumps(
        header,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    raw_bytes = contiguous.tobytes()
    return _PREFIX.pack(_FRAME_MAGIC, len(header_bytes)) + header_bytes + raw_bytes


def parse_preview_frame(payload: bytes) -> tuple[dict, int, np.dtype]:
    """Validate frame framing, header schema, and byte length without materializing sample lists."""
    if type(payload) is not bytes or len(payload) < _PREFIX.size or len(payload) > MAX_FRAME_BYTES:
        raise ValueError("Invalid preview frame size")
    magic, header_len = _PREFIX.unpack_from(payload, 0)
    if magic != _FRAME_MAGIC:
        raise ValueError("Unsupported preview frame version")
    raw_offset = _PREFIX.size + header_len
    if raw_offset > len(payload):
        raise ValueError("Truncated preview frame header")
    try:
        header = strict_json_loads(
            payload[_PREFIX.size:raw_offset].decode("utf-8"), reject_non_finite=True,
        )
    except ValueError as exc:
        raise ValueError("Invalid preview frame header JSON") from exc
    if not isinstance(header, dict):
        raise ValueError("Preview frame header must be a JSON object")

    dtype = _validated_wire_dtype(header.get("wire_dtype"))
    capture_id = header.get("capture_id")
    if not isinstance(capture_id, str) or not capture_id or len(capture_id) > 128:
        raise ValueError("Invalid preview capture_id")
    if type(header.get("sequence_id")) is not int or header["sequence_id"] < 0:
        raise ValueError("Invalid preview sequence_id")
    if not isinstance(header.get("timestamp_ns"), str) or header.get("dtype") not in (dtype.name, dtype.str):
        raise ValueError("Invalid preview timestamp or dtype label")
    original_shape = header.get("original_shape")
    if (type(original_shape) is not list or len(original_shape) != 2
            or any(type(dim) is not int or dim < 0 for dim in original_shape)):
        raise ValueError("Invalid preview original_shape")
    row_count, column_count = original_shape
    rows = header.get("row_indices")
    if (type(rows) is not list or not 1 <= len(rows) <= MAX_ROWS + 1
            or any(type(row) is not int or not 0 <= row < row_count for row in rows)
            or len(set(rows)) != len(rows) or (len(rows) > MAX_ROWS and row_count - 1 not in rows)):
        raise ValueError("Invalid preview row_indices")
    sample_start = header.get("sample_start")
    sample_count = header.get("sample_count")
    trigger_row = header.get("trigger_row_index")
    if (type(sample_start) is not int or sample_start < 0
            or type(sample_count) is not int or not 0 <= sample_count <= MAX_SAMPLES
            or (sample_count > 0 and sample_start + sample_count > column_count)
            or type(trigger_row) is not int or trigger_row != row_count - 1):
        raise ValueError("Invalid preview sample bounds")
    if len(rows) * sample_count > MAX_VALUES:
        raise ValueError("Preview frame exceeds value count limit")

    expected_raw_bytes = len(rows) * sample_count * dtype.itemsize
    if len(payload) - raw_offset != expected_raw_bytes:
        raise ValueError("Preview frame raw byte length mismatch")
    public_header = {name: header.get(name) for name in _PUBLIC_HEADER_FIELDS}
    return public_header, raw_offset, dtype


def decode_preview_values(payload: bytes, raw_offset: int, dtype: np.dtype, shape: tuple[int, int]) -> np.ndarray:
    """Reconstruct a detached 2D numpy array from a validated preview frame."""
    view = memoryview(payload)[raw_offset:]
    return np.frombuffer(view, dtype=dtype).reshape(shape).copy()


def decode_preview_frame(payload: bytes) -> dict:
    """Decode both metadata and ndarray values from a binary preview frame."""
    header, raw_offset, dtype = parse_preview_frame(payload)
    shape = (len(header["row_indices"]), header["sample_count"])
    return {**header, "values": decode_preview_values(payload, raw_offset, dtype, shape)}
