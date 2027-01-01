"""Carry each frame's index in its payload: ``[uint64 little-endian index][raw bytes]``.

Results are placed by this index, so batching, redelivery and several copies
of a stage can't move a frame.
"""

from __future__ import annotations

import struct

import numpy as np

_INDEX = struct.Struct("<Q")
INDEX_BYTES = _INDEX.size


def pack_frame(index: int, raw: bytes) -> bytes:
    return _INDEX.pack(index) + raw


def unpack_frames(frames, shape, dtype=np.float32) -> tuple[np.ndarray, np.ndarray]:
    """Decode a batch of payloads into ``(indices, array)``; array is ``(len(frames), *shape)``."""
    out = np.empty((len(frames), *shape), dtype=dtype)
    want = INDEX_BYTES + out.itemsize * int(np.prod(shape))
    indices = np.empty((len(frames),), dtype=np.int64)
    for i, raw in enumerate(frames):
        if len(raw) != want:
            raise ValueError(f"payload mismatch: got {len(raw)} bytes, expected {want}")
        indices[i] = _INDEX.unpack_from(raw)[0]
        out[i] = np.frombuffer(raw, dtype=dtype, offset=INDEX_BYTES).reshape(shape)
    return indices, out
