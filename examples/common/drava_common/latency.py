"""Split each frame's latency into compute, transport and queuing.

The publish time travels with the frame and every stage adds when its callback
started and when it was done with the frame. For a frame:

    total     = last stage done - publish time
    compute   = time inside the stages' callbacks
    transport = what the hops between them take on an idle link (measured by
                bench right after the run, at the run's message sizes)
    queuing   = the rest: waiting in the stream, in a fetch, for a batch to
                fill, or for a free worker

The three add up to the total. Each node stamps with its own clock; ``offsets``
brings the stamps back to the publisher's.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import numpy as np

TRACE_NAME = "trace.npz"


def now() -> int:
    return time.time_ns()


def _stats(ns: np.ndarray) -> dict:
    ms = ns / 1e6
    return {"mean": float(ms.mean()), "p50": float(np.percentile(ms, 50)),
            "p95": float(np.percentile(ms, 95)), "max": float(ms.max())}


def split(trace: dict, stages: list[str], offsets: dict[str, float],
          links: Optional[dict[str, float]] = None) -> Optional[dict]:
    """``offsets``: {stage: ns its clock is ahead}. ``links``: {stage: ns the hop into it takes}.

    Without ``links`` the hops can't be split, so transport and queuing are None.
    """
    need = ["pub", *(f"{w}:{s}" for s in stages for w in ("start", "end"))]
    if any(k not in trace for k in need):
        return None
    ok = np.all([np.asarray(trace[k]) > 0 for k in need], axis=0)
    if not ok.any():
        return None
    base = np.asarray(trace["pub"])[ok]
    prev = np.zeros(base.shape, dtype=np.float64)  # ns since publish; keeps float precision
    compute, transport, queuing = np.zeros_like(prev), np.zeros_like(prev), np.zeros_like(prev)
    hops, per_stage, backwards, came_from = [], {}, 0, "publisher"
    for s in stages:
        off = offsets.get(s, 0.0)
        start = (np.asarray(trace[f"start:{s}"])[ok] - base) - off
        end = (np.asarray(trace[f"end:{s}"])[ok] - base) - off
        gap = start - prev
        backwards += int((gap < 0).sum())
        hop = {"from": came_from, "to": s, "wait_ms": _stats(gap)}
        if links is not None:
            moving = np.minimum(gap, links[s])
            transport += moving
            queuing += gap - moving
            hop.update(link_ms=links[s] / 1e6, transport_ms=_stats(moving), queuing_ms=_stats(gap - moving))
        hops.append(hop)
        compute += end - start
        per_stage[s] = _stats(end - start)
        prev, came_from = end, s
    return {
        "frames": int(ok.sum()),
        "total_ms": _stats(prev),
        "compute_ms": _stats(compute),
        "transport_ms": _stats(transport) if links is not None else None,
        "queuing_ms": _stats(queuing) if links is not None else None,
        "stage_compute_ms": per_stage,
        "hops": hops,
        "backwards": backwards,  # hops that end before they start: the clock offset is off
    }


def load_trace(path: str | Path) -> dict:
    with np.load(path, allow_pickle=False) as z:
        return {k: z[k] for k in z.files}
