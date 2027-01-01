"""Tests for stages on other nodes and the latency split. ssh is replaced by a local shell.

Run: python examples/common/tests/test_nodes.py
"""
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_nodes"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from test_bench import _FAKE_STAGE, _fake_app  # noqa: E402

from drava_common import bench, cli, latency, nodes  # noqa: E402
from drava_common.bench import BenchOptions, _NodeProc, run_bench, stop_all  # noqa: E402
from drava_common.frame import pack_frame, publish_times  # noqa: E402
from drava_common.sink import Sink  # noqa: E402

MS = 1_000_000


def _tmp() -> Path:
    return Path(tempfile.mkdtemp(dir=_REPO_TMP))


@contextlib.contextmanager
def _fake_ssh():
    """`ssh ... NODE CMD` runs CMD here."""
    saved = nodes._SSH
    nodes._SSH = ["sh", "-c", 'shift 0; exec sh -c "$1"']
    try:
        yield
    finally:
        nodes._SSH = saved


def _cfg(**where):
    return {"stages": [{"name": s, **({"node": n} if n is not None else {})} for s, n in where.items()]}


def test_placement_by_index_name_and_default():
    got = nodes.placement(_cfg(a=None, b=1, c="gpu07.ftm.alcf.anl.gov", d=0), ["gpu06", "gpu07"], "gpu06.x")
    assert got == {"a": "gpu06", "b": "gpu07", "c": "gpu07", "d": "gpu06"}
    try:
        nodes.placement(_cfg(a=1), ["gpu06"], "gpu06")
    except nodes.NodeError as exc:
        assert "--nodes" in str(exc)
    else:
        raise AssertionError("expected NodeError")


def test_reachable_url_replaces_loopback_only():
    assert nodes.reachable_url("nats://127.0.0.1:4333", "gpu06") == "nats://gpu06:4333"
    assert nodes.reachable_url("nats://0.0.0.0", "gpu06") == "nats://gpu06:4222"
    assert nodes.reachable_url("nats://gpu06-ib:4222", "gpu06") == "nats://gpu06-ib:4222"


def test_portable_env_drops_host_specifics():
    got = nodes.portable_env({"PATH": "p", "SSH_TTY": "x", "HOSTNAME": "h", "_": "y", "DRAVA_X": "1"})
    assert got == {"PATH": "p", "DRAVA_X": "1"}


def test_best_offset_uses_quickest_exchange():
    off, err = nodes.best_offset([(0, 9000, 1000), (2000, 7100, 2200), (3000, 9999, 9000)])
    assert off == 5000 and err == 100


def test_clock_offset_against_this_machine_and_unreachable_node():
    with _fake_ssh():
        off, err = nodes.clock_offset("other", rounds=20)
    assert abs(off) <= err < 50 * MS
    saved = nodes._SSH
    nodes._SSH = ["sh", "-c", "echo no route >&2; exit 255"]
    try:
        nodes.clock_offset("gone", rounds=3)
    except nodes.NodeError as exc:
        assert "gone" in str(exc) and "no route" in str(exc)
    else:
        raise AssertionError("expected NodeError")
    finally:
        nodes._SSH = saved


def test_split_adds_up_and_removes_clock_offset():
    base = 1_700_000_000_000_000_000
    pub = base + np.arange(4) * MS
    skew = 500 * MS  # stage2's node is 500 ms ahead
    trace = {"pub": pub, "start:s1": pub + 5 * MS, "end:s1": pub + 15 * MS,
             "start:s2": pub + 18 * MS + skew, "end:s2": pub + 20 * MS + skew}
    r = latency.split(trace, ["s1", "s2"], {"s1": 0, "s2": skew}, {"s1": 1 * MS, "s2": 2 * MS})
    means = {k: r[k]["mean"] for k in ("total_ms", "compute_ms", "transport_ms", "queuing_ms")}
    assert means == {"total_ms": 20.0, "compute_ms": 12.0, "transport_ms": 3.0, "queuing_ms": 5.0}
    assert r["frames"] == 4 and r["backwards"] == 0
    assert [h["queuing_ms"]["mean"] for h in r["hops"]] == [4.0, 1.0]
    assert latency.split(trace, ["s1", "s2"], {}, None)["transport_ms"] is None
    assert latency.split(trace, ["s1", "s3"], {}, None) is None


def test_split_skips_lost_frames_and_flags_bad_clock():
    pub = np.array([10, 20, 30]) * MS
    trace = {"pub": pub, "start:s": np.array([9, 0, 31]) * MS, "end:s": np.array([12, 0, 33]) * MS}
    r = latency.split(trace, ["s"], {}, {"s": 0})
    assert r["frames"] == 2 and r["backwards"] == 1


def test_sink_trace_roundtrip_any_order():
    out = _tmp()
    sink = Sink(out)
    frames = [pack_frame(i, b"x", publish_ns=100 + i) for i in range(3)]
    sink.put_indexed([2, 0, 1], {"x": np.zeros(3)})
    sink.put_trace([2], publish_times(frames)[2:], [("s1", 1, 2)])
    sink.put_trace([0, 1], publish_times(frames)[:2], [["s1", 3, 4]])
    sink.close(3)
    t = latency.load_trace(out / latency.TRACE_NAME)
    assert t["pub"][:3].tolist() == [100, 101, 102]
    assert t["start:s1"][:3].tolist() == [3, 3, 1] and t["end:s1"][:3].tolist() == [4, 4, 2]


def test_node_proc_streams_metrics_and_stops_on_close():
    d = _tmp()
    code = ("import json, os, time\n"
            "print('JetStream ready: x', flush=True)\n"
            "open(os.environ['DRAVA_METRICS_FILE'], 'w').write(json.dumps({'reason': 'rx_eos', 'stage': 's'}) + '\\n')\n"
            "time.sleep(60)\n")
    lines = []
    env = dict(os.environ, DRAVA_METRICS_FILE=str(d / "m.jsonl"))
    with _fake_ssh():
        p = _NodeProc("s", [sys.executable, "-c", code], d, env, d / "s.log", lines.append, node="other")
        assert bench._wait(lambda: p.eos_record() is not None, 10), p.tail()
        t = time.monotonic()
        stop_all([p])
    assert not p.alive() and time.monotonic() - t < 3
    assert lines[0].startswith("JetStream ready:") and "@@drava" not in p.tail()


def _run_two_nodes(**kw):
    app, srv = _fake_app(_FAKE_STAGE.replace('rec = {', _TRACE + 'rec = {'))
    (app / "crashed").write_text("x")
    saved = bench.nodes.reachable_url, bench.nodes.probe_link
    bench.nodes.reachable_url = lambda url, here: url
    bench.nodes.probe_link = lambda node, url, sizes, python: {s: 1000.0 for s in sizes}
    try:
        with _fake_ssh():
            return run_bench(BenchOptions(app_dir=app, run_dir=app / "run", reuse_nats=True, timeout_s=10,
                                          env={"CRASH_ONCE": str(app / "crashed")}, **kw))
    finally:
        bench.nodes.reachable_url, bench.nodes.probe_link = saved
        srv.close()


_TRACE = """\
if name == "stage2":
    sys.path.insert(0, %r)
    from drava_common.sink import Sink
    sink = Sink()
    sink.put(0, {"x": [0.0] * 10})
    t = time.time_ns()
    sink.put_trace(list(range(10)), [t - 9000000] * 10,
                   [("stage1", t - 8000000, t - 5000000), ("stage2", t - 1000000, t)])
    sink.close(10)
""" % str(_REPO / "examples" / "common")
_TRACE_REC = '"rx_items": 10, "rx_bytes": 1000, '


def test_run_bench_stage_on_other_node():
    global _FAKE_STAGE
    saved, _FAKE_STAGE = _FAKE_STAGE, _FAKE_STAGE.replace('"rx_items": 10, ', _TRACE_REC)
    try:
        r = _run_two_nodes(sets=["stages.stage2.node=1"], nodes=["here", "other"])
    finally:
        _FAKE_STAGE = saved
    assert r["status"] == "ok", r["error"]
    assert r["nodes"]["stage2"] == "other" and r["nodes"]["stage1"] != "other"
    assert r["loss_free"] is True
    lat = r["latency"]
    assert abs(lat["total_ms"]["mean"] - 9) < 1 and abs(lat["compute_ms"]["mean"] - 4) < 0.01
    parts = sum(lat[k]["mean"] for k in ("compute_ms", "transport_ms", "queuing_ms"))
    assert abs(parts - lat["total_ms"]["mean"]) < 1e-6
    assert list(lat["clock"]) == ["other"] and lat["hops"][1]["message_bytes"] == 100
    assert "latency: mean" in bench.summary(r) and "stage2 on other" in bench.summary(r)
    json.dumps(r)


def test_run_bench_refuses_stage_on_login_node():
    r = _run_two_nodes(sets=["stages.stage2.node=jlselogin4"])
    assert r["status"] == "fail" and "login node" in r["error"]


def test_cli_forwards_nodes():
    args = cli.build_parser().parse_args(["bench", "x", "--nodes", "gpu06,gpu07"])
    fwd = cli._bench_forward_args(args)
    assert fwd[fwd.index("--nodes") + 1] == "gpu06,gpu07"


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
