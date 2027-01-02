"""Tests for bench/remote helpers. Nothing here starts nats, stages, or ssh.

Run: python examples/common/tests/test_bench.py
"""
import contextlib
import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_bench"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import bench, cli, ledger, remote  # noqa: E402
from drava_common.bench import (  # noqa: E402
    BenchError,
    BenchOptions,
    _Proc,
    apply_sets,
    build_result,
    default_publisher_cmd,
    default_stage_cmd,
    dump_yaml,
    looks_like_login,
    nats_config_text,
    read_eos_record,
    run_bench,
    set_path,
    stop_all,
)
from drava_common.config import load_yaml  # noqa: E402
from drava_common.remote import RemoteOptions, plan, plan_tune, preflight, repo_root  # noqa: E402
from drava_common.schema import validate_report  # noqa: E402

PTYCHONN = _REPO / "examples" / "ptychonn"


def _tmp() -> Path:
    return Path(tempfile.mkdtemp(dir=_REPO_TMP))


def test_set_path_by_stage_name_index_and_section():
    cfg = load_yaml(PTYCHONN / "pipeline.yaml")
    set_path(cfg, "stages.stage2.runtime.threads", 8)
    set_path(cfg, "stages.0.ingress.fetch_batch", 64)
    set_path(cfg, "publisher.rate_hz", 0)
    set_path(cfg, "stages.stage1.metrics.output_path", "/x.jsonl")
    assert cfg["stages"][1]["runtime"]["threads"] == 8
    assert cfg["stages"][0]["ingress"]["fetch_batch"] == 64
    assert cfg["publisher"]["rate_hz"] == 0
    assert cfg["stages"][0]["metrics"]["output_path"] == "/x.jsonl"


def test_set_path_unknown_stage_raises():
    try:
        set_path(load_yaml(PTYCHONN / "pipeline.yaml"), "stages.nope.runtime.threads", 1)
    except BenchError as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("expected BenchError")


def test_apply_sets_coerces_values_and_copies():
    raw = load_yaml(PTYCHONN / "pipeline.yaml")
    cfg = apply_sets(raw, ["stages.stage1.runtime.callback_serialize=true",
                           "stages.stage1.runtime.callback_batch=512"])
    assert cfg["stages"][0]["runtime"]["callback_serialize"] is True
    assert cfg["stages"][0]["runtime"]["callback_batch"] == 512
    assert raw["stages"][0]["runtime"]["callback_batch"] == 256


def test_dump_yaml_roundtrips_and_validates():
    cfg = apply_sets(load_yaml(PTYCHONN / "pipeline.yaml"), ["publisher.rate_hz=2000"])
    p = _tmp() / "pipeline.yaml"
    p.write_text(dump_yaml(cfg) + "\n", encoding="utf-8")
    assert load_yaml(p) == cfg
    assert validate_report(p)["ok"]


def test_nats_config_from_template_sets_port_and_store_once():
    text = nats_config_text((PTYCHONN / "nats.conf").read_text(), 4333, Path("/r/nats-store"))
    assert text.startswith("port: 4333\n")
    assert text.count("store_dir") == 1 and '"/r/nats-store"' in text
    assert "max_payload: 8MB" in text and "4222" not in text and "jsdata" not in text


def test_nats_config_without_template():
    text = nats_config_text(None, 4222, Path("/s"))
    assert "port: 4222" in text and 'store_dir: "/s"' in text and "jetstream {" in text


def test_read_eos_record_picks_last_eos_for_stage():
    f = _tmp() / "m.jsonl"
    f.write_text("\n".join([
        json.dumps({"reason": "periodic", "stage": "stage1", "rx_items": 1}),
        "not json",
        json.dumps({"reason": "rx_eos", "stage": "stage2", "rx_items": 9}),
        json.dumps({"reason": "rx_eos", "stage": "stage1", "rx_items": 5}),
        json.dumps({"reason": "tx_eos", "stage": "stage1", "rx_items": 6}),
    ]), encoding="utf-8")
    assert read_eos_record(f, "stage1")["rx_items"] == 6
    assert read_eos_record(f, "stage3") is None
    assert read_eos_record(f.with_name("missing.jsonl"), "stage1") is None


def _result(published, first_rx, manifest=None):
    return build_result(status="ok", error=None, cfg={}, run_dir=Path("/r"),
                        stage_names=["stage1", "stage2"],
                        records={"stage1": {"rx_items": first_rx}, "stage2": {}},
                        publisher={"frames": published}, first_frame_t=10.0, done_t=12.5,
                        wall_s=20.0, manifest=manifest)


def test_build_result_loss_free_and_e2e():
    r = _result(100, 100)
    assert r["loss_free"] is True and r["e2e_s"] == 2.5 and r["frames_published"] == 100
    assert _result(100, 99)["loss_free"] is False
    assert _result(100, 100, {"complete": False})["loss_free"] is False


def test_link_counts_catch_loss_between_stages():
    # Counts from a real JLSE run: stage1 sent 625 batches plus the EOS marker.
    def res(received):
        return build_result(status="ok", error=None, cfg={}, run_dir=Path("/r"),
                            stage_names=["stage1", "stage2"],
                            records={"stage1": {"rx_items": 10000, "tx_msgs": 626},
                                     "stage2": {"rx_items": received, "tx_msgs": 0}},
                            publisher={"frames": 10000}, first_frame_t=0.0, done_t=1.0,
                            wall_s=2.0, manifest=None)
    ok = res(625)
    assert ok["loss_free"] is True
    assert ok["links"] == [{"from": "stage1", "to": "stage2", "sent": 625, "received": 625}]
    assert res(624)["loss_free"] is False
    died = build_result(status="fail", error="stage stage2 exited before EOS", cfg={}, run_dir=Path("/r"),
                        stage_names=["stage1", "stage2"], records={"stage1": {"rx_items": 10000, "tx_msgs": 626}},
                        publisher={"frames": 10000}, first_frame_t=0.0, done_t=None, wall_s=2.0, manifest=None)
    assert died["loss_free"] is None and died["links"] == []


def test_default_commands():
    assert default_stage_cmd("stage2", PTYCHONN, "py") == ["py", "app_stage2.py"]
    assert default_stage_cmd("stage1", PTYCHONN, "py") == ["py", "app.py"]
    assert default_publisher_cmd(PTYCHONN, "py") == ["py", "publisher_jetstream.py"]
    try:
        default_publisher_cmd(_tmp(), "py")
    except BenchError:
        pass
    else:
        raise AssertionError("expected BenchError")


def test_run_bench_rejects_bad_config_without_starting_anything():
    app = _tmp()
    (app / "pipeline.yaml").write_text("transport: {type: natss}\nstages:\n  - name: s1\n")
    r = run_bench(BenchOptions(app_dir=app, run_dir=app / "run"))
    assert r["status"] == "fail" and "invalid config" in r["error"]
    assert (app / "run" / "result.json").is_file()


def test_run_bench_socket_transport_not_supported_yet():
    app = _tmp()
    shutil.copy(_REPO / "tests" / "base_index_ordering.yaml", app / "pipeline.yaml")
    r = run_bench(BenchOptions(app_dir=app, run_dir=app / "run"))
    assert r["status"] == "fail" and "nats" in r["error"]


_FAKE_STAGE = """\
import json, os, pathlib, sys, time
name = os.environ["DRAVA_STAGE_NAME"]
metrics = pathlib.Path(os.environ["DRAVA_METRICS_FILE"])
marker = pathlib.Path(os.environ["CRASH_ONCE"])
if name == "stage1" and not marker.exists():
    marker.write_text("x")
    print("free(): invalid size", flush=True)
    sys.exit(134)
print("JetStream ready: fake", flush=True)
while not (metrics.parent / "publisher.json").exists():
    time.sleep(0.05)
rec = {"reason": "rx_eos", "stage": name, "rx_items": 10, "tx_msgs": 11 if name == "stage1" else 0}
metrics.write_text(json.dumps(rec) + "\\n")
time.sleep(60)
"""

_FAKE_PUB = """\
import json, os
print("[publisher] first frame at t=0", flush=True)
open(os.environ["DRAVA_PUBLISHER_METRICS_FILE"], "w").write(json.dumps({"frames": 10}))
"""


def _fake_app(stage_code):
    """App dir with fake stages on a listening port; returns (app, socket)."""
    import socket

    app = _tmp()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    (app / "pipeline.yaml").write_text(
        "transport: {type: nats, nats_url: 'nats://127.0.0.1:%d'}\n"
        "publisher: {num_frames: 10, rate_hz: 0}\n"
        "stages:\n"
        "  - name: stage1\n    runtime: {threads: 2}\n"
        "    ingress: {stream: A, subject: a, durable: d1}\n    egress: {stream: B, subject: b}\n"
        "  - name: stage2\n    runtime: {threads: 2}\n"
        "    ingress: {stream: B, subject: b, durable: d2}\n    egress: {forward_eos: false}\n" % port)
    (app / "app.py").write_text(stage_code)
    (app / "publisher.py").write_text(_FAKE_PUB)
    return app, srv


def test_run_bench_fake_pipeline_retries_startup_crash():
    app, srv = _fake_app(_FAKE_STAGE)
    try:
        r = run_bench(BenchOptions(app_dir=app, run_dir=app / "run", reuse_nats=True, timeout_s=10,
                                   env={"CRASH_ONCE": str(app / "crashed")}))
    finally:
        srv.close()
    assert r["status"] == "ok", r["error"]
    assert r["startup_retries"] == 1 and "exited during startup" in r["startup_crashes"][0]
    assert (app / "run" / "startup_crash_1" / "stage1.log").read_text().startswith("free()")
    assert r["loss_free"] is True and r["links"][0]["sent"] == r["links"][0]["received"] == 10
    assert r["e2e_s"] is not None and r["e2e_s"] > 0
    assert "oracle" not in r


_FAKE_SINK = """\
if name == "stage2":
    (metrics.parent / "graded_env").write_text(os.environ.get("KERNELS", "unset"))
    import numpy as np
    sys.path.insert(0, %r)
    from drava_common.sink import Sink
    sink = Sink()
    sink.put(0, {"x": np.arange(10.0)})
    sink.close(10)
""" % str(_REPO / "examples" / "common")


def test_run_bench_oracle_verdict_sets_status():
    import numpy as np

    app, srv = _fake_app(_FAKE_STAGE.replace("rec = {", _FAKE_SINK + "rec = {"))
    (app / "crashed").write_text("x")
    (app / "task.yaml").write_text("oracle:\n  env: {KERNELS: fixed}\n  mode: allclose\n  rtol: 0\n  atol: 0.01\n")
    for name, off in (("good", 0.001), ("bad", 0.1)):
        (app / name).mkdir()
        np.savez(app / name / "outputs.npz", x=np.arange(10.0) + off)
    try:
        got = {ref: run_bench(BenchOptions(app_dir=app, run_dir=app / f"run_{ref}", reuse_nats=True, timeout_s=10,
                                           env={"CRASH_ONCE": str(app / "crashed")}, oracle=ref))
               for ref in ("good", "bad")}
    finally:
        srv.close()
    assert got["good"]["status"] == "ok" and got["good"]["oracle"]["pass"], got["good"]["error"]
    assert got["bad"]["status"] == "fail" and "oracle failed: x" in got["bad"]["error"]
    saved = json.loads((app / "run_bad" / "result.json").read_text())
    assert saved["oracle"]["pass"] is False
    assert (app / "run_good" / "graded_env").read_text() == "fixed"
    rec = ledger.make_record(saved, app_dir=app, source="bench", executor="local")
    assert rec["oracle"] == {"pass": False, "reference": str(app / "bad")}


def test_run_bench_missing_reference_stops_before_running():
    app = _tmp()
    try:
        run_bench(BenchOptions(app_dir=app, run_dir=app / "run", oracle="nope"))
    except BenchError as exc:
        assert "no reference" in str(exc)
    else:
        raise AssertionError("expected BenchError")
    assert not (app / "run").exists()


def test_remote_plan_commands():
    opts = RemoteOptions(host="jlse", remote_repo="~/drava", setup="~/drava_env.sh")
    cmds, local_run, run_rel = plan(opts, PTYCHONN, ["--set", "publisher.rate_hz=0"], stamp="S")
    assert repo_root(PTYCHONN) == _REPO
    assert run_rel == "examples/ptychonn/drava_runs/S"
    assert local_run == PTYCHONN / "drava_runs" / "S"
    assert cmds[0] == ["ssh", "jlse", "mkdir -p ~/drava/examples/ptychonn"]
    assert cmds[1][-1] == "jlse:~/drava/examples/ptychonn/"
    run = cmds[-2]
    assert run[:2] == ["ssh", "jlse"]
    assert "source ~/drava_env.sh && cd ~/drava &&" in run[2]
    assert "--executor local --run-dir examples/ptychonn/drava_runs/S" in run[2]
    assert "publisher.rate_hz=0" in run[2]
    assert cmds[-1][-2:] == ["jlse:~/drava/examples/ptychonn/drava_runs/S/", f"{local_run}/"]


def test_remote_plan_no_sync():
    cmds, _, _ = plan(RemoteOptions(host="h", sync=False), PTYCHONN, [], stamp="S")
    assert len(cmds) == 2 and cmds[0][0] == "ssh" and cmds[1][0] == "rsync"


def test_remote_sync_skips_run_dirs_and_caches():
    cmds, _, _ = plan(RemoteOptions(host="jlse"), PTYCHONN, [], stamp="S")
    rsyncs = [c for c in cmds[:-1] if c[0] == "rsync"]
    assert len(rsyncs) == 4
    for c in rsyncs:
        assert "--exclude=drava_runs/" in c and "--exclude=drava_tune/" in c and "--exclude=__pycache__/" in c
        assert not any(a.startswith("--filter") for a in c)  # macOS openrsync has no dir-merge


def _unwrap_hop(argv):
    """['ssh', host, "ssh -o BatchMode=yes NODE 'bash -lc ...'"] -> (host, node, remote command)."""
    outer = shlex.split(argv[2])
    assert outer[:3] == ["ssh", "-o", "BatchMode=yes"]
    inner = shlex.split(outer[4])
    assert inner[:2] == ["bash", "-lc"]
    return argv[1], outer[3], inner[2]


def test_remote_plan_hops_to_node():
    opts = RemoteOptions(host="jlse", node="gpu06", setup="~/drava_env.sh")
    cmds, _, _ = plan(opts, PTYCHONN, ["--set", "publisher.rate_hz=0", "--env", "X=a b"], stamp="S")
    host, node, cmd = _unwrap_hop(cmds[-2])
    assert (host, node) == ("jlse", "gpu06")
    args = shlex.split(cmd)
    assert args[:4] == ["source", "~/drava_env.sh", "&&", "cd"]
    i = args.index("./drava-pipeline")
    assert args[i:i + 6] == ["./drava-pipeline", "bench", "examples/ptychonn", "--executor", "local", "--run-dir"]
    assert args[-2:] == ["--env", "X=a b"]
    assert cmds[0][:2] == ["ssh", "jlse"] and cmds[-1][0] == "rsync"  # copies go to the login node


class _Done:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


@contextlib.contextmanager
def _fake_subprocess_run(reply):
    seen = []
    saved = remote.subprocess.run
    remote.subprocess.run = lambda cmd, **kw: (seen.append(cmd), reply)[1]
    try:
        yield seen
    finally:
        remote.subprocess.run = saved


def test_preflight_refuses_login_node():
    with _fake_subprocess_run(_Done(0, "motd\njlselogin4\n")) as seen:
        try:
            preflight(RemoteOptions(host="jlse"))
        except BenchError as exc:
            assert "login node" in str(exc) and "--remote-node" in str(exc)
        else:
            raise AssertionError("expected BenchError")
    assert seen == [["ssh", "jlse", "hostname"]]
    with _fake_subprocess_run(_Done(0, "gpu06\n")) as seen:
        assert preflight(RemoteOptions(host="jlse", node="gpu06")) == "gpu06"
    assert seen == [["ssh", "jlse", "ssh -o BatchMode=yes gpu06 hostname"]]
    with _fake_subprocess_run(_Done(255, "", "Permission denied")):
        try:
            preflight(RemoteOptions(host="jlse", node="gpu07"))
        except BenchError as exc:
            assert "gpu07 via jlse" in str(exc) and "Permission denied" in str(exc)
        else:
            raise AssertionError("expected BenchError")


def test_looks_like_login():
    assert looks_like_login("jlselogin4") and looks_like_login("polaris-login-01.hsn.cm")
    assert not looks_like_login("gpu06") and not looks_like_login("x3005c0s7b0n0")


def test_run_bench_refuses_on_login_node():
    app = _tmp()
    saved = bench.socket.gethostname
    bench.socket.gethostname = lambda: "jlselogin4"
    try:
        run_bench(BenchOptions(app_dir=PTYCHONN, run_dir=app / "run"))
    except BenchError as exc:
        assert "login node" in str(exc)
    else:
        raise AssertionError("expected BenchError")
    finally:
        bench.socket.gethostname = saved
    assert not (app / "run").exists()


def test_stop_all_interrupts_then_kills():
    d = _tmp()
    polite = "import time\ntry:\n    time.sleep(60)\nexcept KeyboardInterrupt:\n    pass\n"
    stubborn = "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\nprint('up', flush=True)\ntime.sleep(60)\n"
    procs = [_Proc("polite", [sys.executable, "-c", polite], d, None, d / "p.log"),
             _Proc("stubborn", [sys.executable, "-c", stubborn], d, None, d / "s.log")]
    time.sleep(0.5)
    t = time.monotonic()
    stop_all(procs, grace_s=1.0)
    assert time.monotonic() - t < 4 and not any(p.alive() for p in procs)
    assert procs[0].p.returncode == 0 and procs[1].p.returncode != 0


def test_plan_tune_runs_whole_search_remotely():
    opts = RemoteOptions(host="jlse", node="gpu06", setup="~/drava_env.sh")
    space = _tmp() / "my space.yaml"
    space.write_text("params: {a.b: [1]}\n")
    cmds, local_out, out_rel = plan_tune(opts, PTYCHONN, space, ["--policy", "ytopt", "--budget", "6"], "T")
    assert out_rel == "examples/ptychonn/drava_tune/T" and local_out == PTYCHONN / "drava_tune" / "T"
    assert cmds[0] == ["ssh", "jlse", "mkdir -p ~/drava/examples/ptychonn ~/drava/examples/ptychonn/drava_tune/T"]
    assert cmds[-3][-1] == "jlse:~/drava/examples/ptychonn/drava_tune/T/space.yaml"
    _, node, cmd = _unwrap_hop(cmds[-2])
    args = shlex.split(cmd)
    i = args.index("./drava-pipeline")
    assert node == "gpu06" and args[i + 1:i + 4] == ["tune", "examples/ptychonn", "--executor"]
    for flag, val in (("--space", f"{out_rel}/space.yaml"), ("--out-dir", out_rel),
                      ("--ledger", f"{out_rel}/ledger.jsonl"), ("--budget", "6")):
        assert args[args.index(flag) + 1] == val
    assert cmds[-1][-2:] == [f"jlse:~/drava/{out_rel}/", f"{local_out}/"]


def test_cli_rejects_remote_node_without_ssh():
    args = cli.build_parser().parse_args(["bench", str(PTYCHONN), "--remote-node", "gpu06"])
    with contextlib.redirect_stderr(io.StringIO()) as err:
        assert args.func(args) == 2
    assert "--remote-node needs --executor ssh:HOST" in err.getvalue()


def test_cli_forwards_bench_flags_and_rejects_unknown_executor():
    args = cli.build_parser().parse_args([
        "bench", str(PTYCHONN), "--set", "a.b=1", "--app-cmd", "stage1=python app.py",
        "--timeout", "60", "--executor", "ssh:jlse", "--oracle", "drava_refs/r"])
    fwd = cli._bench_forward_args(args)
    assert fwd[:4] == ["--app-cmd", "stage1=python app.py", "--set", "a.b=1"]
    assert fwd[fwd.index("--oracle") + 1] == "drava_refs/r"
    assert "--timeout" in fwd and "--executor" not in fwd
    bad = cli.build_parser().parse_args(["bench", str(PTYCHONN), "--executor", "slurm"])
    with contextlib.redirect_stderr(io.StringIO()):
        assert bad.func(bad) == 2


def test_fetch_overflow_names_the_stage():
    cfg = {"stages": [{"name": "stage1", "ingress": {"fetch_batch": 16}}]}
    frames = {"stage1": {"rx_items": 2, "rx_bytes": 2 * (4 * 2**20 + 16)}}
    assert "fetch_batch 16 x 4.00 MB" in bench.fetch_overflow(cfg, frames)[0]
    cfg["stages"][0]["ingress"]["fetch_batch"] = 8
    assert bench.fetch_overflow(cfg, frames) == [] and bench.fetch_overflow(cfg, {}) == []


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
