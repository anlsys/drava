"""Carry each frame's index and publish time in its payload.

Layout: ``[uint64 index][uint64 publish time, ns since epoch][raw bytes]``,
little-endian. Results are placed by the index, so batching, redelivery and
several copies of a stage can't move a frame. The time is for latency.
"""

from __future__ import annotations

import struct
import time
from typing import Optional

import numpy as np

_HEADER = struct.Struct("<QQ")
HEADER_BYTES = _HEADER.size


def pack_frame(index: int, raw: bytes, publish_ns: Optional[int] = None) -> bytes:
    """Call it right before publishing: the time defaults to now."""
    return _HEADER.pack(index, time.time_ns() if publish_ns is None else publish_ns) + raw


def publish_times(frames) -> np.ndarray:
    """Publish time of each payload, ns since epoch."""
    return np.array([_HEADER.unpack_from(raw)[1] for raw in frames], dtype=np.int64)


def unpack_frames(frames, shape, dtype=np.float32) -> tuple[np.ndarray, np.ndarray]:
    """Decode a batch of payloads into ``(indices, array)``; array is ``(len(frames), *shape)``."""
    out = np.empty((len(frames), *shape), dtype=dtype)
    want = HEADER_BYTES + out.itemsize * int(np.prod(shape))
    indices = np.empty((len(frames),), dtype=np.int64)
    for i, raw in enumerate(frames):
        if len(raw) != want:
            raise ValueError(f"payload mismatch: got {len(raw)} bytes, expected {want}")
        indices[i] = _HEADER.unpack_from(raw)[0]
        out[i] = np.frombuffer(raw, dtype=dtype, offset=HEADER_BYTES).reshape(shape)
    return indices, out
