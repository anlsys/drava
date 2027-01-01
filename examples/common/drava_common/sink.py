"""Collect a terminal stage's results by frame index and save them.

Writes are assignments guarded by a seen-mask, so JetStream redelivery is
harmless, and a lock keeps parallel callbacks safe. ``close()`` writes
``outputs.npz`` and ``manifest.json`` to ``$DRAVA_OUTPUT_DIR`` if set, plus
``trace.npz`` if the app called ``put_trace``.
``DRAVA_SINK_ARRAYS=0`` leaves the per-frame arrays out of the file; bench
sets it when there is no ``--oracle``, so timing runs don't pay for the write.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np

from .latency import TRACE_NAME

OUTPUT_DIR_ENV = "DRAVA_OUTPUT_DIR"
ARRAYS_ENV = "DRAVA_SINK_ARRAYS"


def as_arrays(value: Any) -> dict[str, np.ndarray]:
    if isinstance(value, Mapping):
        return {str(k): np.asarray(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return {f"out{i}": np.asarray(v) for i, v in enumerate(value)}
    return {"data": np.asarray(value)}


def _missing_ranges(mask: np.ndarray, limit: int = 50) -> list[list[int]]:
    out: list[list[int]] = []
    missing = np.flatnonzero(~mask)
    if missing.size == 0:
        return out
    start = prev = int(missing[0])
    for i in map(int, missing[1:]):
        if i != prev + 1:
            out.append([start, prev + 1])
            if len(out) >= limit:
                return out
            start = i
        prev = i
    out.append([start, prev + 1])
    return out[:limit]


class Sink:
    def __init__(self, output_dir: Optional[str | Path] = None):
        env_dir = os.getenv(OUTPUT_DIR_ENV, "")
        self.output_dir = Path(output_dir) if output_dir else (Path(env_dir) if env_dir else None)
        self._want_arrays = os.getenv(ARRAYS_ENV, "1") != "0"
        self._lock = threading.Lock()
        self._arrays: dict[str, np.ndarray] = {}
        self._seen = np.zeros((0,), dtype=bool)
        self._results: dict[str, np.ndarray] = {}
        self._trace: dict[str, np.ndarray] = {}
        self.duplicates = 0

    @property
    def save_arrays(self) -> bool:
        return self.output_dir is not None and self._want_arrays

    def _grow(self, n: int, template: dict[str, np.ndarray]) -> None:
        cur = self._seen.shape[0]
        cap = cur if n <= cur else max(n, cur * 2, 64)
        if cap > cur:
            seen = np.zeros((cap,), dtype=bool)
            seen[:cur] = self._seen
            self._seen = seen
        for name, a in template.items():
            if name not in self._arrays:
                self._arrays[name] = np.zeros((cap, *a.shape[1:]), dtype=a.dtype)
        for name, old in list(self._arrays.items()):
            if old.shape[0] < cap:
                new = np.zeros((cap, *old.shape[1:]), dtype=old.dtype)
                new[: old.shape[0]] = old
                self._arrays[name] = new

    def put(self, start: int, values: Any) -> None:
        """Store frames ``[start, start + n)``; arrays have leading dim ``n``."""
        arrs = as_arrays(values)
        end = start + len(next(iter(arrs.values())))
        with self._lock:
            self._grow(end, arrs)
            self.duplicates += int(self._seen[start:end].sum())
            for name, a in arrs.items():
                self._arrays[name][start:end] = a
            self._seen[start:end] = True

    def put_indexed(self, indices: list[int], values: Any) -> None:
        """Store frames at arbitrary indices."""
        arrs = as_arrays(values)
        idx = np.asarray(indices, dtype=np.int64)
        if idx.size == 0:
            return
        with self._lock:
            self._grow(int(idx.max()) + 1, arrs)
            self.duplicates += int(self._seen[idx].sum())
            for name, a in arrs.items():
                self._arrays[name][idx] = a
            self._seen[idx] = True

    def put_trace(self, indices, publish_ns, hops) -> None:
        """Record the frames' publish times and ``hops``: (stage, callback start, done), all in ns."""
        idx = np.asarray(indices, dtype=np.int64)
        if idx.size == 0:
            return
        cols = {"pub": np.asarray(publish_ns, dtype=np.int64)}
        for stage, start, end in hops:
            cols[f"start:{stage}"], cols[f"end:{stage}"] = start, end
        need = int(idx.max()) + 1
        with self._lock:
            for name, value in cols.items():
                col = self._trace.get(name)
                if col is None or col.shape[0] < need:
                    new = np.zeros((max(need, 2 * len(col) if col is not None else 1024),), dtype=np.int64)
                    if col is not None:
                        new[: col.shape[0]] = col
                    col = self._trace[name] = new
                col[idx] = value

    def put_result(self, name: str, value: Any) -> None:
        """Store a whole-stream result, e.g. a stitched image."""
        with self._lock:
            self._results[name] = np.asarray(value)

    @property
    def frames_received(self) -> int:
        return int(self._seen.sum())

    def _extent(self) -> int:
        seen = np.flatnonzero(self._seen)
        return int(seen[-1]) + 1 if seen.size else 0

    def arrays(self, frames: Optional[int] = None) -> dict[str, np.ndarray]:
        n = frames if frames is not None else self._extent()
        with self._lock:
            self._grow(n, {})  # missing tail frames read as zeros
        return {k: v[:n] for k, v in self._arrays.items()}

    def results(self) -> dict[str, np.ndarray]:
        return dict(self._results)

    def manifest(self, frames_expected: Optional[int] = None) -> dict:
        n = int(frames_expected) if frames_expected else self._extent()
        mask = np.zeros((n,), dtype=bool)
        m = min(n, self._seen.shape[0])
        mask[:m] = self._seen[:m]
        received = int(mask.sum())
        return {
            "frames_expected": n,
            "frames_received": received,
            "duplicates": self.duplicates,
            "missing_ranges": _missing_ranges(mask),
            "complete": received == n,
            "outputs": {k: {"dtype": v.dtype.str, "shape": [n, *v.shape[1:]]} for k, v in self._arrays.items()},
            "results": {k: {"dtype": v.dtype.str, "shape": list(v.shape)} for k, v in self._results.items()},
        }

    def close(self, frames_expected: Optional[int] = None) -> dict:
        """Write outputs.npz + manifest.json (if output_dir is set); return the manifest."""
        with self._lock:
            manifest = self.manifest(frames_expected)
            if self.output_dir is not None:
                t0 = time.monotonic()
                self.output_dir.mkdir(parents=True, exist_ok=True)
                n = manifest["frames_expected"]
                self._grow(n, {})
                payload = {k: v[:n] for k, v in self._arrays.items()} if self.save_arrays else {}
                payload.update({f"result:{k}": v for k, v in self._results.items()})
                np.savez(self.output_dir / "outputs.npz", **payload)
                if self._trace:
                    size = max(c.shape[0] for c in self._trace.values())
                    np.savez(self.output_dir / TRACE_NAME,
                             **{k: np.pad(c, (0, size - c.shape[0])) for k, c in self._trace.items()})
                manifest["arrays_saved"] = self.save_arrays
                manifest["write_s"] = time.monotonic() - t0
                (self.output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest


def load_outputs(path: str | Path) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    """Load outputs.npz (or a dir holding it) as (per_frame, results)."""
    p = Path(path)
    if p.is_dir():
        p = p / "outputs.npz"
    per_frame: dict[str, np.ndarray] = {}
    results: dict[str, np.ndarray] = {}
    with np.load(p, allow_pickle=False) as z:
        for k in z.files:
            if k.startswith("result:"):
                results[k.removeprefix("result:")] = z[k]
            else:
                per_frame[k] = z[k]
    return per_frame, results
