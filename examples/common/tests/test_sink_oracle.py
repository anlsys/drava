"""Tests for drava_common.sink and drava_common.oracle (pure Python + numpy).

Run: python examples/common/tests/test_sink_oracle.py
"""
import contextlib
import io
import json
import os
import random
import sys
import tempfile
import threading
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_sink_oracle"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import cli, oracle  # noqa: E402
from drava_common.frame import pack_frame, unpack_frames  # noqa: E402
from drava_common.sink import Sink, load_outputs  # noqa: E402


def _chunks(n=23, size=4, seed=0):
    """(start, array) pieces covering frames [0, n), like a terminal stage receives."""
    data = np.random.default_rng(seed).random((n, 3)).astype(np.float32)
    return data, [(s, data[s: s + size]) for s in range(0, n, size)]


def _fill(chunks, threads=1):
    sink = Sink()
    if threads == 1:
        for s, a in chunks:
            sink.put(s, {"x": a})
    else:
        def work(part):
            for s, a in part:
                sink.put(s, {"x": a})
        ts = [threading.Thread(target=work, args=(chunks[k::threads],)) for k in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    return sink


# --------------------------------------------------------------------------- #
# sink
# --------------------------------------------------------------------------- #
def test_sink_order_redelivery_and_threads_give_same_result():
    data, chunks = _chunks()
    shuffled = chunks[:]
    random.Random(1).shuffle(shuffled)
    duplicated = shuffled + shuffled[:3]
    for variant in (chunks, shuffled, duplicated):
        for threads in (1, 4):
            sink = _fill(variant, threads)
            assert np.array_equal(sink.arrays(23)["x"], data)
            assert sink.manifest(23)["complete"]


def test_sink_counts_duplicates_without_double_applying():
    data, chunks = _chunks(n=8, size=4)
    sink = _fill(chunks + chunks[:1])
    m = sink.manifest(8)
    assert m["frames_received"] == 8 and m["duplicates"] == 4
    assert np.array_equal(sink.arrays(8)["x"], data)


def test_sink_put_indexed_and_missing_ranges():
    sink = Sink()
    sink.put_indexed([5, 1, 3], np.array([[5.0], [1.0], [3.0]]))
    m = sink.manifest(6)
    assert m["frames_received"] == 3 and m["missing_ranges"] == [[0, 1], [2, 3], [4, 5]]


def test_sink_close_writes_outputs_and_manifest():
    d = Path(tempfile.mkdtemp(dir=_REPO_TMP))
    _, chunks = _chunks(n=6, size=3)
    sink = _fill(chunks)
    sink.output_dir = d
    sink.put_result("total", sink.arrays(6)["x"].sum(axis=0))
    m = sink.close(8)  # expected 8, only 6 arrived
    assert m["missing_ranges"] == [[6, 8]] and not m["complete"]
    per_frame, results = load_outputs(d)
    assert per_frame["x"].shape == (8, 3) and "total" in results
    assert json.loads((d / "manifest.json").read_text())["frames_received"] == 6


def test_sink_pads_missing_tail_with_zeros():
    d = Path(tempfile.mkdtemp(dir=_REPO_TMP))
    sink = Sink(output_dir=d)
    sink.put(0, {"x": np.ones((4, 2))})
    assert sink.arrays(100)["x"].shape == (100, 2)
    sink.close(200)
    assert load_outputs(d)[0]["x"].shape == (200, 2)


def test_sink_without_arrays_still_counts_and_saves_results():
    d = Path(tempfile.mkdtemp(dir=_REPO_TMP))
    os.environ["DRAVA_SINK_ARRAYS"] = "0"
    try:
        sink = Sink(output_dir=d)
    finally:
        del os.environ["DRAVA_SINK_ARRAYS"]
    sink.put_indexed([1, 0], {"x": np.ones((2, 2))})
    sink.put_indexed([2], {})
    sink.put_result("total", np.array([3.0]))
    m = sink.close(3)
    assert m["complete"] and m["arrays_saved"] is False
    per_frame, results = load_outputs(d)
    assert per_frame == {} and set(results) == {"total"}


def test_frame_index_roundtrip_and_size_check():
    data = np.random.default_rng(0).random((3, 4, 5)).astype(np.float32)
    order = [7, 2, 2**40]
    idx, out = unpack_frames([pack_frame(i, a.tobytes()) for i, a in zip(order, data)], (4, 5))
    assert idx.tolist() == order and np.array_equal(out, data)
    try:
        unpack_frames([data[0].tobytes()], (4, 5))
    except ValueError as exc:
        assert "expected 88" in str(exc)
    else:
        raise AssertionError("expected ValueError")


# --------------------------------------------------------------------------- #
# oracle
# --------------------------------------------------------------------------- #
def test_oracle_modes():
    ref = {"x": np.linspace(0, 1, 100, dtype=np.float32).reshape(10, 10)}
    noisy = {"x": ref["x"] + 1e-6}
    assert oracle.compare(ref, ref, {"mode": "exact"})["pass"]
    assert not oracle.compare(noisy, ref, {"mode": "exact"})["pass"]
    assert oracle.compare(noisy, ref, {"mode": "allclose", "rtol": 1e-4, "atol": 1e-5})["pass"]
    assert oracle.compare(noisy, ref, {"mode": "psnr", "threshold": 60})["pass"]
    labels = {"y": np.array([0, 1, 2, 2])}
    assert oracle.compare({"y": np.array([0, 1, 2, 1])}, labels, {"mode": "accuracy", "threshold": 0.75})["pass"]


def test_oracle_reports_shape_missing_nan_and_permutation():
    ref = {"x": np.arange(6.0).reshape(3, 2)}
    assert not oracle.compare({"x": np.zeros((2, 2))}, ref)["pass"]
    r = oracle.compare({}, ref)
    assert not r["pass"] and "missing from pipeline outputs" in r["errors"][0]
    assert not oracle.compare({"x": np.full((3, 2), np.nan)}, ref)["pass"]
    perm = {"x": ref["x"][[2, 0, 1]]}
    assert not oracle.compare(perm, ref, {"mode": "exact"})["pass"]
    assert oracle.compare(perm, ref, {"mode": "exact", "permutation_invariant": True})["pass"]


def test_oracle_per_output_overrides():
    ref = {"a": np.zeros(3), "b": np.zeros(3)}
    out = {"a": ref["a"], "b": ref["b"] + 0.1}
    spec = {"mode": "allclose", "rtol": 0, "atol": 0.01}
    assert not oracle.compare(out, ref, spec)["pass"]
    assert oracle.compare(out, ref, {**spec, "per_output": {"b": {"atol": 0.2}}})["pass"]
    assert not oracle.compare(out, ref, {**spec, "per_output": {"c": {"atol": 1}}})["pass"]
    ref, out = ({f"result:{k}": v for k, v in d.items()} for d in (ref, out))
    assert oracle.compare(out, ref, {**spec, "per_output": {"b": {"atol": 0.2}}})["pass"]


def _write_outputs(noise: float) -> Path:
    d = Path(tempfile.mkdtemp(dir=_REPO_TMP))
    s = Sink(output_dir=d)
    s.put(0, {"score": np.ones((4, 1)) + noise})
    s.put_result("mean", np.array([1.0 + noise]))
    s.close(4)
    return d


def test_oracle_compare_files_includes_results():
    r = oracle.compare_files(_write_outputs(0.0), _write_outputs(0.0), {"mode": "exact"})
    assert r["pass"] and set(r["per_output"]) == {"score", "result:mean"}, r


def test_cli_oracle_with_task_spec():
    d1, d2 = _write_outputs(0.0), _write_outputs(1e-7)
    task = d1 / "task.yaml"
    task.write_text("oracle: {mode: allclose, rtol: 1.0e-5, atol: 1.0e-6}\n", encoding="utf-8")
    for argv, want in ((["oracle", str(d1), str(d2), "--task", str(task), "--json"], 0),
                       (["oracle", str(d1), str(d2), "--mode", "exact"], 1)):
        args = cli.build_parser().parse_args(argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert args.func(args) == want, buf.getvalue()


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
