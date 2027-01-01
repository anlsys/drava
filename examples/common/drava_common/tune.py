"""Search pipeline settings by running `bench` once per configuration.

Policies: ytopt (Bayesian optimization, as in the paper), random, grid.
Each evaluation is one bench run (local or over ssh), so the cost of the
search is the sum of those runs and is recorded.

Space file::

    objective: e2e_s        # dotted path into result.json
    goal: min               # min | max
    params:
      stages.stage1.runtime.threads: [4, 8, 12, 16]      # one key
      timeout_ms:                                          # several keys
        set: [stages.stage1.ingress.fetch_timeout_ms,
              stages.stage2.ingress.fetch_timeout_ms]
        values: [100, 200, 500]
      env.DRAVA_INFER_BATCH: [128, 256, 512, 1024]         # env var
    start:                  # optional, ytopt only: configs to run first
      - {stages.stage1.runtime.threads: 8, timeout_ms: 200, env.DRAVA_INFER_BATCH: 512}
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .config import load_yaml

POLICIES = ("ytopt", "random", "grid")
TUNE_DIRNAME = "drava_tune"


class TuneError(RuntimeError):
    pass


@dataclass
class Param:
    name: str
    keys: list[str]
    values: list[Any]


@dataclass
class Space:
    params: list[Param]
    objective: str = "e2e_s"
    goal: str = "min"
    start: list[dict[str, Any]] = field(default_factory=list)

    @property
    def size(self) -> int:
        return math.prod(len(p.values) for p in self.params)

    def decode(self, index: int) -> dict[str, Any]:
        """Mixed-radix index -> {param: value}."""
        out = {}
        for p in reversed(self.params):
            index, r = divmod(index, len(p.values))
            out[p.name] = p.values[r]
        return {p.name: out[p.name] for p in self.params}

    def to_bench(self, point: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
        """{param: value} -> (bench --set items, env vars)."""
        sets, env = [], {}
        for p in self.params:
            for key in p.keys:
                if key.startswith("env."):
                    env[key[4:]] = str(point[p.name])
                else:
                    sets.append(f"{key}={point[p.name]}")
        return sets, env


def load_space(path: str | Path, objective: Optional[str] = None, goal: Optional[str] = None) -> Space:
    raw = load_yaml(path)
    params = []
    for name, spec in (raw.get("params") or {}).items():
        if isinstance(spec, dict):
            keys, values = list(spec.get("set") or []), list(spec.get("values") or [])
        else:
            keys, values = [name], list(spec or [])
        if not keys or not values:
            raise TuneError(f"param '{name}' needs keys and at least one value")
        params.append(Param(str(name), [str(k) for k in keys], values))
    if not params:
        raise TuneError(f"{path}: no params")
    space = Space(params, str(objective or raw.get("objective", "e2e_s")), str(goal or raw.get("goal", "min")))
    if space.goal not in ("min", "max"):
        raise TuneError(f"goal must be min or max, got {space.goal!r}")
    allowed = {p.name: p.values for p in params}
    for point in raw.get("start") or []:
        if not isinstance(point, dict) or set(point) != set(allowed):
            raise TuneError(f"start point must set exactly {list(allowed)}, got {point!r}")
        for name, value in point.items():
            if value not in allowed[name]:
                raise TuneError(f"start point: {name}={value!r} is not in {allowed[name]}")
        space.start.append({name: point[name] for name in allowed})
    return space


def get_path(data: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


# --------------------------------------------------------------------------- #
# Policies: ask() -> (point, token) or None; tell(token, value, ok)
# --------------------------------------------------------------------------- #
def _lattice_stride(size: int) -> int:
    """Step near size/golden ratio that shares no factor with size."""
    stride = max(1, round(size * 0.6180339887498949))
    while math.gcd(stride, size) != 1:
        stride += 1
    return stride


class GridPolicy:
    """Evenly spread points: every value of every knob is used about equally often.

    Taking every (size/budget)-th config instead would freeze the last knobs.
    """

    def __init__(self, space: Space, budget: int, seed: int = 0):
        self.space, self.next, self.end = space, 0, min(budget, space.size)
        self.stride, self.offset = _lattice_stride(space.size), seed % space.size

    def ask(self):
        if self.next >= self.end:
            return None
        point = self.space.decode((self.offset + self.next * self.stride) % self.space.size)
        self.next += 1
        return point, None

    def tell(self, token, value, ok):
        pass


class RandomPolicy(GridPolicy):
    """Uniform sampling without replacement."""

    def __init__(self, space: Space, budget: int, seed: int = 0):
        super().__init__(space, budget, seed)
        rng = random.Random(seed)
        if space.size <= 10_000_000:
            self.order = rng.sample(range(space.size), self.end)
        else:
            seen: set[int] = set()
            while len(seen) < self.end:
                seen.add(rng.randrange(space.size))
            self.order = list(seen)

    def ask(self):
        if self.next >= self.end:
            return None
        point = self.space.decode(self.order[self.next])
        self.next += 1
        return point, None


class YtoptPolicy:
    """ytopt ask/tell with the same settings as examples/ptychonn/tune_two_stage_ytopt.py."""

    def __init__(self, space: Space, budget: int, seed: int = 2345, initial_points: int = 12,
                 learner: str = "RF", acq_func: str = "gp_hedge"):
        try:
            import ConfigSpace as CS
            import ConfigSpace.hyperparameters as CSH
            from ytopt.search.optimizer import Optimizer
        except Exception as exc:  # noqa: BLE001
            raise TuneError(f"ytopt is not installed ({exc}); use --policy random|grid or install ytopt") from exc
        self.space = space
        self.names = {f"p{i}": p.name for i, p in enumerate(space.params)}
        cs = CS.ConfigurationSpace(seed=seed)
        hps = [CSH.CategoricalHyperparameter(k, choices=space.params[i].values)
               for i, k in enumerate(self.names)]
        cs.add(hps) if hasattr(cs, "add") else cs.add_hyperparameters(hps)
        self.opt = Optimizer(num_workers=1, space=cs, learner=learner, liar_strategy="cl_max",
                             acq_func=acq_func, set_KAPPA=1.96, set_SEED=seed,
                             set_NI=min(initial_points, budget))
        # Newer sklearn rejects skopt's NaN fill for int categoricals; there are
        # no inactive dimensions here, so 0 is safe.
        sk_space = getattr(getattr(self.opt, "_optimizer", None), "space", None)
        for attr in ("imp_const", "imp_const_inv"):
            imp = getattr(sk_space, attr, None)
            if imp is not None and hasattr(imp, "fill_value"):
                imp.fill_value = 0
        order = cs.get_hyperparameter_names() if hasattr(cs, "get_hyperparameter_names") else list(cs)
        self.queue = [{k: p[self.names[k]] for k in order} for p in space.start[:budget]]
        n_random = min(initial_points, budget) - len(self.queue)
        if n_random > 0:
            self.queue += self.opt.ask_initial(n_points=n_random)
        self.pending: list = []

    def ask(self):
        if not self.queue:
            if self.pending:
                self.opt.tell(self.pending)
                self.pending = []
            asked = list(self.opt.ask(n_points=1))
            self.queue = list(asked[0]) if asked else []
        if not self.queue:
            return None
        raw = self.queue.pop(0)
        point = {self.names[k]: (v.item() if hasattr(v, "item") else v) for k, v in raw.items()}
        return point, raw

    def tell(self, token, value, ok):
        if ok:
            key = self.opt.make_key(token.values())
            if key not in self.opt.evals:  # a start point; ytopt did not propose it
                self.opt.evals[key] = value
                self.opt.counter += 1
            self.pending.append((token, value))
        else:  # failed runs are dropped, not scored, as in the paper script
            key = self.opt.make_key(token.values())
            if key in self.opt.evals:
                del self.opt.evals[key]
                self.opt.counter -= 1


def make_policy(name: str, space: Space, budget: int, seed: int, initial_points: int):
    if name == "ytopt":
        return YtoptPolicy(space, budget, seed=seed, initial_points=initial_points)
    if name == "random":
        return RandomPolicy(space, budget, seed)
    if name == "grid":
        return GridPolicy(space, budget, seed)
    raise TuneError(f"unknown policy {name!r} (use one of {POLICIES})")


# --------------------------------------------------------------------------- #
# Loop
# --------------------------------------------------------------------------- #
Runner = Callable[[list[str], dict[str, str], Path], dict]


def run_tune(app_dir: Path, space: Space, policy_name: str, budget: int, runner: Runner,
             seed: int = 2345, initial_points: int = 12, out_dir: Optional[Path] = None,
             log: Callable[[str], None] = print) -> dict:
    """``runner(sets, env, run_dir) -> result.json dict`` runs one bench.

    Run dirs are ``OUT/runs/eNNNN``, so the out dir holds the whole search.
    """
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(out_dir) if out_dir else Path(app_dir) / TUNE_DIRNAME / f"{stamp}_{policy_name}"
    out.mkdir(parents=True, exist_ok=True)
    policy = make_policy(policy_name, space, budget, seed, initial_points)
    sign = 1.0 if space.goal == "min" else -1.0

    evals: list[dict] = []
    best: Optional[dict] = None
    t0 = time.monotonic()
    log(f"tune: {policy_name}, budget {budget} of {space.size} configs, "
        f"{space.goal} {space.objective} -> {out}")

    with open(out / "evals.jsonl", "w", encoding="utf-8") as jf:
        for i in range(1, budget + 1):
            asked = policy.ask()
            if asked is None:
                break
            point, token = asked
            sets, env = space.to_bench(point)
            run_rel = f"runs/e{i:04d}"
            t = time.monotonic()
            result = runner(sets, env, out / run_rel)
            elapsed = time.monotonic() - t
            value = get_path(result, space.objective)
            ok = result.get("status") == "ok" and isinstance(value, (int, float)) and math.isfinite(value)
            policy.tell(token, sign * value if ok else None, ok)

            rec = {"eval": i, "params": point, "status": result.get("status"),
                   "objective": value if ok else None, "elapsed_s": elapsed,
                   "run_dir": run_rel, "error": result.get("error")}
            if ok and (best is None or sign * value < sign * best["objective"]):
                best = rec
            rec["best_so_far"] = best["objective"] if best else None
            evals.append(rec)
            jf.write(json.dumps(rec) + "\n")
            jf.flush()
            shown = f"{value:.4g}" if ok else f"FAIL ({result.get('error') or result.get('status')})"
            log(f"  [{i}/{budget}] {space.objective}={shown}  {point}")

    n_ok = sum(1 for e in evals if e["objective"] is not None)
    summary = {
        "policy": policy_name, "budget": budget, "space_size": space.size,
        "objective": space.objective, "goal": space.goal, "seed": seed,
        "evals": len(evals), "ok": n_ok, "failed": len(evals) - n_ok,
        "search_wall_s": time.monotonic() - t0,
        "mean_eval_s": (sum(e["elapsed_s"] for e in evals) / len(evals)) if evals else None,
        "best": best, "out_dir": str(out),
        "params": {p.name: {"keys": p.keys, "values": p.values} for p in space.params},
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _write_csv(out / "evals.csv", evals, space)
    return summary


def _write_csv(path: Path, evals: list[dict], space: Space) -> None:
    names = [p.name for p in space.params]
    cols = ["eval", *names, "status", "objective", "best_so_far", "elapsed_s", "run_dir"]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for e in evals:
            w.writerow({**{k: e.get(k) for k in cols}, **e["params"]})
