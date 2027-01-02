"""Tests for the run ledger, the run budget, and `status`. No drava, nats, or ssh.

Run: python examples/common/tests/test_ledger.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_ledger"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import bench, cli, ledger  # noqa: E402
from drava_common.status import format_status, status_report  # noqa: E402


def _tmp() -> Path:
    return Path(tempfile.mkdtemp(dir=_REPO_TMP))


def _app() -> Path:
    app = _tmp() / "app"
    with contextlib.redirect_stdout(io.StringIO()):
        assert cli.main(["new-app", "demo", "--dir", str(app), "--stages", "2"]) == 0
    return app


def _ok(e2e=1.5, **extra):
    return {"status": "ok", "error": None, "host": "gpu06", "run_dir": "/r", "loss_free": True,
            "e2e_s": e2e, "frames_published": 100, "wall_s": 9.0, "stages": [], "metrics": {}, **extra}


@contextlib.contextmanager
def _fake_run_bench(results):
    """Patch bench.run_bench; each call pops the next result and records its options."""
    calls = []

    def fake(opts):
        calls.append(opts)
        return dict(results.pop(0) if isinstance(results, list) else results)

    saved = bench.run_bench
    bench.run_bench = fake
    try:
        yield calls
    finally:
        bench.run_bench = saved


@contextlib.contextmanager
def _env(**kv):
    saved = {k: os.environ.get(k) for k in kv}
    os.environ.update({k: str(v) for k, v in kv.items()})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _quiet(fn, *a):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a)
    return rc, out.getvalue(), err.getvalue()


def test_append_read_and_budget():
    path = _tmp() / "sub" / "ledger.jsonl"
    assert ledger.read(path) == [] and ledger.remaining(path, 2) == 2
    ledger.append(path, {"status": "ok"})
    ledger.append(path, {"status": "fail"})
    path.write_text(path.read_text() + "torn line\n")
    assert [r["status"] for r in ledger.read(path)] == ["ok", "fail"]
    ledger.check_budget(path, 3)
    ledger.check_budget(path, None)
    try:
        ledger.check_budget(path, 2)
    except ledger.BudgetExhausted as exc:
        assert "2 runs" in str(exc)
    else:
        raise AssertionError("expected BudgetExhausted")


def test_default_path_and_env_budget():
    with _env(DRAVA_LEDGER="", DRAVA_BUDGET=""):
        assert ledger.default_path("x") == Path("x/drava_runs/ledger.jsonl")
        assert ledger.env_budget() is None
    with _env(DRAVA_LEDGER="/s/l.jsonl", DRAVA_BUDGET="64"):
        assert ledger.default_path("x") == Path("/s/l.jsonl") and ledger.env_budget() == 64
    with _env(DRAVA_BUDGET="lots"):
        try:
            ledger.env_budget()
        except bench.BenchError:
            pass
        else:
            raise AssertionError("expected BenchError")


def test_make_record_and_app_hash():
    app = _app()
    rec = ledger.make_record({**_ok(), "error": "stage1 died\ntraceback..."}, app_dir=app,
                             source="tune:ytopt", executor="ssh:jlse/gpu06", sets=["a.b=1"], env={"X": "1"})
    assert rec["app"] == str(app.resolve()) and rec["executor"] == "ssh:jlse/gpu06"
    assert rec["error"] == "stage1 died" and rec["sets"] == ["a.b=1"] and rec["e2e_s"] == 1.5
    h = ledger.app_hash(app)
    (app / "drava_runs").mkdir()
    (app / "drava_runs" / "x.py").write_text("ignored")
    assert ledger.app_hash(app) == h
    (app / "app.py").write_text((app / "app.py").read_text() + "\n# changed\n")
    assert ledger.app_hash(app) != h


def test_cli_bench_appends_each_run_and_refuses_past_budget():
    app = _app()
    with _env(DRAVA_LEDGER="", DRAVA_BUDGET=""), _fake_run_bench(_ok()) as calls:
        for _ in range(2):
            rc, _, _ = _quiet(cli.main, ["bench", str(app), "--budget", "2", "--set", "publisher.rate_hz=0"])
            assert rc == 0
        rc, _, err = _quiet(cli.main, ["bench", str(app), "--budget", "2"])
    assert rc == 3 and "budget used up" in err and len(calls) == 2
    recs = ledger.read(app / "drava_runs" / "ledger.jsonl")
    assert len(recs) == 2 and recs[0]["source"] == "bench" and recs[0]["sets"] == ["publisher.rate_hz=0"]


def test_failed_runs_count_and_env_budget_applies():
    app = _app()
    path = _tmp() / "session.jsonl"
    fail = {"status": "fail", "error": "boom", "run_dir": "/r"}
    with _env(DRAVA_LEDGER=str(path), DRAVA_BUDGET="1"), _fake_run_bench([fail]):
        assert _quiet(cli.main, ["bench", str(app)])[0] == 1
        assert _quiet(cli.main, ["bench", str(app)])[0] == 3
    assert [r["status"] for r in ledger.read(path)] == ["fail"]


def test_remote_only_refuses_local_runs_without_using_budget():
    app = _app()
    path = _tmp() / "session.jsonl"
    with _env(DRAVA_LEDGER=str(path), DRAVA_REMOTE_ONLY="1"), _fake_run_bench(_ok()) as calls:
        rc, _, err = _quiet(cli.main, ["bench", str(app)])
    assert rc == 2 and "DRAVA_REMOTE_ONLY" in err and not calls and ledger.read(path) == []


def test_cli_tune_stops_at_env_budget_and_logs_runs():
    app = _app()
    space = _tmp() / "space.yaml"
    space.write_text("params:\n  stages.stage1.runtime.threads: [2, 4, 8]\n  publisher.rate_hz: [0, 1000]\n")
    path = _tmp() / "session.jsonl"
    ledger.append(path, {"status": "ok"})
    out = _tmp() / "t"
    with _env(DRAVA_LEDGER=str(path), DRAVA_BUDGET="3"), _fake_run_bench([_ok(3.0), _ok(2.0)]) as calls:
        rc, _, _ = _quiet(cli.main, ["tune", str(app), "--space", str(space), "--policy", "random",
                                     "--budget", "10", "--out-dir", str(out)])
        assert rc == 0 and len(calls) == 2
        assert calls[0].run_dir == out / "runs" / "e0001"
        assert _quiet(cli.main, ["tune", str(app), "--space", str(space), "--policy", "grid"])[0] == 3
    recs = ledger.read(path)
    assert len(recs) == 3 and recs[-1]["source"] == "tune:random"
    assert json.loads((out / "summary.json").read_text())["evals"] == 2


def test_status_checks_in_order_with_warnings():
    app = _app()
    path = app / "drava_runs" / "ledger.jsonl"
    rep = status_report(app)
    assert [rep["checks"][c]["state"] for c in ("validate", "lint", "bench", "oracle")] == \
        ["pass", "pass", "not run", "not run"]
    assert rep["next"] == "bench" and not rep["warnings"] and not rep["ok"]

    ledger.append(path, ledger.make_record(_ok(), app_dir=app, source="bench", executor="local"))
    rep = status_report(app)
    assert rep["checks"]["bench"]["state"] == "pass" and rep["next"] == "oracle"

    ledger.append(path, ledger.make_record(_ok(oracle={"pass": True}), app_dir=app, source="bench",
                                           executor="local"))
    rep = status_report(app, budget=64)
    assert rep["ok"] and rep["next"] is None and rep["runs"] == 2
    assert "OK:" in format_status(rep) and "of 64" in format_status(rep)

    (app / "app.py").write_text((app / "app.py").read_text() + "\n# edit\n")
    rep = status_report(app)
    assert not rep["ok"] and rep["checks"]["bench"]["stale"] and rep["next"] == "bench"
    assert any("app changed since the last bench" in w for w in rep["warnings"])

    (app / "pipeline.yaml").write_text("transport: {type: natss}\nstages:\n  - name: s1\n")
    rep = status_report(app)
    assert rep["checks"]["validate"]["state"] == "fail" and rep["next"] == "validate"
    assert any(w.startswith("bench ran but validate failed") for w in rep["warnings"])


def test_status_only_counts_this_apps_runs_and_failed_oracle():
    app, other = _app(), _app()
    path = _tmp() / "shared.jsonl"
    ledger.append(path, ledger.make_record(_ok(), app_dir=other, source="bench", executor="local"))
    rep = status_report(app, ledger_path=path)
    assert rep["checks"]["bench"]["state"] == "not run" and rep["runs"] == 1 and rep["app_runs"] == 0
    ledger.append(path, ledger.make_record(_ok(oracle={"pass": False}), app_dir=app, source="bench",
                                           executor="local"))
    rep = status_report(app, ledger_path=path)
    assert rep["checks"]["oracle"]["state"] == "fail" and rep["next"] == "oracle"
    rc, out, _ = _quiet(cli.main, ["status", str(app), "--ledger", str(path), "--json"])
    assert rc == 1 and json.loads(out)["checks"]["bench"]["state"] == "pass"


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
