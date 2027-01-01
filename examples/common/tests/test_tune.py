"""Tests for drava_common.tune with a fake runner (no bench, no drava).

Run: python examples/common/tests/test_tune.py
"""
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_tune"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import cli  # noqa: E402
from drava_common.tune import (  # noqa: E402
    GridPolicy,
    RandomPolicy,
    TuneError,
    YtoptPolicy,
    load_space,
    run_tune,
)

SPACE = """\
objective: e2e_s
goal: min
params:
  stages.stage1.runtime.threads: [1, 2, 4]
  env.BATCH: [8, 16]
  timeout:
    set: [stages.stage1.ingress.fetch_timeout_ms, stages.stage2.ingress.fetch_timeout_ms]
    values: [100, 200]
"""


def _tmp() -> Path:
    return Path(tempfile.mkdtemp(dir=_REPO_TMP))


def _space(text=SPACE, **kw):
    p = _tmp() / "space.yaml"
    p.write_text(text, encoding="utf-8")
    return load_space(p, **kw)


def fake_runner(fail_when=None):
    """e2e_s is smallest at threads=4, BATCH=16, timeout=100."""
    calls = []

    def run(sets, env, name):
        kv = dict(s.split("=", 1) for s in sets)
        threads = int(kv["stages.stage1.runtime.threads"])
        timeout = int(kv["stages.stage1.ingress.fetch_timeout_ms"])
        assert kv["stages.stage2.ingress.fetch_timeout_ms"] == str(timeout)
        batch = int(env["BATCH"])
        calls.append((threads, batch, timeout))
        if fail_when and fail_when(threads, batch, timeout):
            return {"status": "fail", "error": "boom", "run_dir": name}
        return {"status": "ok", "e2e_s": 10.0 / threads + 8.0 / batch + timeout / 1000,
                "metrics": {"stage1": {"stage_total_fps": threads * batch}}, "run_dir": name}
    run.calls = calls
    return run


def test_load_space_shorthand_multikey_and_paper_space():
    s = _space()
    assert s.size == 12 and [p.name for p in s.params][-1] == "timeout"
    sets, env = s.to_bench(s.decode(0))
    assert env == {"BATCH": "8"} and "stages.stage2.ingress.fetch_timeout_ms=100" in sets
    assert load_space(_REPO / "examples" / "ptychonn" / "tune_space.yaml").size == 12288


def test_load_space_errors():
    for bad in ("params: {}\n", "goal: up\nparams:\n  a.b: [1]\n", "params:\n  x:\n    set: [a.b]\n"):
        try:
            _space(bad)
        except TuneError:
            continue
        raise AssertionError(f"expected TuneError for {bad!r}")


def test_decode_covers_space_once():
    s = _space()
    points = {tuple(s.decode(i).values()) for i in range(s.size)}
    assert len(points) == s.size


def test_grid_and_random_policies():
    s = _space()
    grid = GridPolicy(s, budget=5)
    assert [grid.ask()[0] for _ in range(5)][0] == s.decode(0) and grid.ask() is None
    r1 = RandomPolicy(s, budget=12, seed=1)
    pts = [tuple(r1.ask()[0].values()) for _ in range(12)]
    assert len(set(pts)) == 12 and r1.ask() is None
    r2 = RandomPolicy(s, budget=12, seed=1)
    assert pts == [tuple(r2.ask()[0].values()) for _ in range(12)]
    r3 = RandomPolicy(s, budget=12, seed=2)
    assert pts != [tuple(r3.ask()[0].values()) for _ in range(12)]


def test_grid_spreads_over_every_knob():
    for name in ("tune_space.yaml", "tune_space_nodes.yaml"):
        s = load_space(_REPO / "examples" / "ptychonn" / name)
        for seed in (0, 1, 2345):
            g = GridPolicy(s, budget=64, seed=seed)
            pts = [g.ask()[0] for _ in range(64)]
            assert len({tuple(p.values()) for p in pts}) == 64
            for p in s.params:
                counts = [sum(x[p.name] == v for x in pts) for v in p.values]
                even = 64 / len(p.values)
                assert all(0.5 * even <= c <= 1.5 * even for c in counts), (name, seed, p.name, counts)


def test_start_points_are_checked():
    good = "start:\n  - {stages.stage1.runtime.threads: 4, env.BATCH: 16, timeout: 100}\n"
    assert _space(SPACE + good).start == [{"stages.stage1.runtime.threads": 4, "env.BATCH": 16, "timeout": 100}]
    for bad in ("start:\n  - {env.BATCH: 16}\n", good.replace("16", "17")):
        try:
            _space(SPACE + bad)
        except TuneError:
            continue
        raise AssertionError(f"expected TuneError for {bad!r}")


def test_ytopt_runs_start_points_first():
    try:
        import ytopt  # noqa: F401
    except ImportError:
        print("  (skipped: ytopt not installed here)")
        return
    s = _space(SPACE + "start:\n  - {stages.stage1.runtime.threads: 2, env.BATCH: 16, timeout: 200}\n"
                       "  - {stages.stage1.runtime.threads: 1, env.BATCH: 8, timeout: 100}\n")
    run = fake_runner(fail_when=lambda t, b, to: t == 1)  # the second start point fails
    summary = run_tune(_tmp(), s, "ytopt", 8, run, initial_points=3, out_dir=_tmp(), log=lambda m: None)
    assert run.calls[:2] == [(2, 16, 200), (1, 8, 100)]
    assert summary["evals"] == 8 and summary["best"]["params"]["stages.stage1.runtime.threads"] == 4


def test_run_tune_grid_finds_best_and_writes_files():
    s = _space()
    out = _tmp() / "t"
    summary = run_tune(_tmp(), s, "grid", 50, fake_runner(), out_dir=out, log=lambda m: None)
    assert summary["evals"] == 12 and summary["ok"] == 12
    assert summary["best"]["params"] == {"stages.stage1.runtime.threads": 4, "env.BATCH": 16, "timeout": 100}
    lines = [json.loads(x) for x in (out / "evals.jsonl").read_text().splitlines()]
    trace = [x["best_so_far"] for x in lines]
    assert trace == sorted(trace, reverse=True)
    assert (out / "evals.csv").is_file() and json.loads((out / "summary.json").read_text())["policy"] == "grid"


def test_run_tune_keeps_runs_inside_out_dir():
    s = _space()
    out = _tmp() / "t"
    seen = []

    def run(sets, env, run_dir):
        seen.append(run_dir)
        return {"status": "ok", "e2e_s": 1.0, "run_dir": str(run_dir)}

    run_tune(_tmp(), s, "grid", 2, run, out_dir=out, log=lambda m: None)
    assert seen == [out / "runs" / "e0001", out / "runs" / "e0002"]
    lines = [json.loads(x) for x in (out / "evals.jsonl").read_text().splitlines()]
    assert [x["run_dir"] for x in lines] == ["runs/e0001", "runs/e0002"]


def test_run_tune_goal_max_on_nested_metric():
    s = _space(objective="metrics.stage1.stage_total_fps", goal="max")
    summary = run_tune(_tmp(), s, "random", 12, fake_runner(), out_dir=_tmp(), log=lambda m: None)
    assert summary["best"]["objective"] == 64


def test_run_tune_failures_are_recorded_not_best():
    s = _space()
    run = fake_runner(fail_when=lambda t, b, to: t == 4)
    summary = run_tune(_tmp(), s, "grid", 12, run, out_dir=_tmp(), log=lambda m: None)
    assert summary["failed"] == 4 and summary["ok"] == 8
    assert summary["best"]["params"]["stages.stage1.runtime.threads"] == 2


def test_ytopt_policy():
    try:
        import ytopt  # noqa: F401
    except ImportError:
        try:
            YtoptPolicy(_space(), budget=4)
        except TuneError as exc:
            assert "ytopt is not installed" in str(exc)
            print("  (ytopt not installed here; checked the error path only)")
            return
        raise AssertionError("expected TuneError without ytopt")
    summary = run_tune(_tmp(), _space(), "ytopt", 10, fake_runner(), initial_points=4,
                       out_dir=_tmp(), log=lambda m: None)
    assert summary["evals"] == 10 and summary["best"] is not None


def test_cli_tune_parses_and_rejects_unknown_executor():
    space = _tmp() / "s.yaml"
    space.write_text(SPACE, encoding="utf-8")
    args = cli.build_parser().parse_args([
        "tune", str(_REPO / "examples" / "ptychonn"), "--space", str(space),
        "--policy", "random", "--budget", "3", "--executor", "slurm"])
    assert args.policy == "random" and args.budget == 3
    with contextlib.redirect_stderr(io.StringIO()):
        assert args.func(args) == 2
    fwd = cli._bench_forward_args(args, ["a.b=1"], {"X": "2"})
    assert ["--set", "a.b=1"] == fwd[fwd.index("--set"):fwd.index("--set") + 2]
    assert "X=2" in fwd


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
