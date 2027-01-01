"""Run ledger and run budget.

Every bench run, including each tune evaluation, appends one JSON line to the
ledger (``APP/drava_runs/ledger.jsonl`` unless ``--ledger`` or
``$DRAVA_LEDGER`` says otherwise). With a budget of N, a run is refused once
the ledger holds N runs, so every search can be held to the same number of
runs. Use a fresh ledger per search.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Optional

from .bench import RUNS_DIRNAME, BenchError

LEDGER_NAME = "ledger.jsonl"
LEDGER_ENV = "DRAVA_LEDGER"
BUDGET_ENV = "DRAVA_BUDGET"
_APP_FILES = ("*.py", "*.yaml", "*.yml", "*.conf")


class BudgetExhausted(BenchError):
    pass


def default_path(app_dir) -> Path:
    env = os.getenv(LEDGER_ENV, "").strip()
    return Path(env) if env else Path(app_dir) / RUNS_DIRNAME / LEDGER_NAME


def env_budget() -> Optional[int]:
    raw = os.getenv(BUDGET_ENV, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise BenchError(f"${BUDGET_ENV} must be an integer, got {raw!r}") from None


def read(path) -> list[dict]:
    p = Path(path)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def remaining(path, budget: Optional[int]) -> Optional[int]:
    if budget is None:
        return None
    return max(0, budget - len(read(path)))


def check_budget(path, budget: Optional[int]) -> None:
    left = remaining(path, budget)
    if left == 0:
        raise BudgetExhausted(f"budget used up: {budget} runs already in {path}")


@contextlib.contextmanager
def locked(path):
    """One run at a time per ledger; parallel calls wait their turn."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "w", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def app_hash(app_dir) -> str:
    """Short hash of the app's top-level sources: tells which version a run measured."""
    app = Path(app_dir)
    h = hashlib.sha256()
    for f in sorted({f for pat in _APP_FILES for f in app.glob(pat) if f.is_file()}):
        h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def _verdict(report) -> Optional[dict]:
    if not report:
        return None
    return {"pass": report["pass"], "reference": report.get("reference_path")}


def make_record(result: dict, *, app_dir, source: str, executor: str,
                sets=(), env=None) -> dict:
    err = result.get("error")
    return {
        "time": dt.datetime.now().isoformat(timespec="seconds"),
        "app": str(Path(app_dir).resolve()),
        "app_hash": app_hash(app_dir),
        "source": source,
        "executor": executor,
        "host": result.get("host"),
        "nodes": result.get("nodes"),
        "run_dir": result.get("run_dir"),
        "status": result.get("status"),
        "loss_free": result.get("loss_free"),
        "e2e_s": result.get("e2e_s"),
        "latency_ms": ((result.get("latency") or {}).get("total_ms") or {}).get("mean"),
        "frames": result.get("frames_published"),
        "wall_s": result.get("wall_s"),
        "oracle": _verdict(result.get("oracle")),
        "sets": list(sets),
        "env": dict(env or {}),
        "error": err.strip().splitlines()[0] if err else None,
    }


def append(path, record: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
