"""Tests for `drava-pipeline lint` on small apps written in the normal
`drava.run(func)` style. Pure Python; lint only parses the files.

Run: python examples/common/tests/test_lint.py
"""
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_lint"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import cli  # noqa: E402
from drava_common.lint import lint_app  # noqa: E402

PIPELINE = """\
pipeline: {name: toy}
transport: {type: nats}
stages:
  - name: stage1
    ingress: {stream: FRAMES, subject: frames.raw, durable: s1}
    egress:  {stream: MID, subject: frames.stage1}
  - name: stage2
    ingress: {stream: MID, subject: frames.stage1, durable: s2}
    egress:  {forward_eos: false}
"""

GOOD_STAGE1 = '''\
import drava
import numpy as np
from schema import decode, encode


def func(frames, base_index):
    for raw in frames:
        start, x = decode(raw)
        rc = drava.publish_py(encode(start, x * 2))
        if rc != drava.DRAVA_SUCCESS:
            raise RuntimeError(rc)


drava.run(func)
'''

GOOD_STAGE2 = '''\
import drava
from drava_common.sink import Sink
from schema import decode

sink = Sink()


def func(frames, base_index):
    for raw in frames:
        start, x = decode(raw)
        sink.put(start, {"x": x})


def finalize(expected_frames):
    sink.close(expected_frames)


drava.run(func, on_end_of_stream=finalize)
'''

SCHEMA = '''\
def decode(raw):
    return 0, raw


def encode(start, x):
    return x
'''


def _app(files: dict) -> Path:
    d = Path(tempfile.mkdtemp(dir=_REPO_TMP, prefix="app_"))
    base = {"pipeline.yaml": PIPELINE, "app.py": GOOD_STAGE1,
            "app_stage2.py": GOOD_STAGE2, "schema.py": SCHEMA}
    base.update(files)
    for rel, text in base.items():
        (d / rel).write_text(text, encoding="utf-8")
    return d


def _rules(report):
    return {(i["rule"], i["level"]) for i in report["issues"]}


def test_good_app_is_clean_and_helpers_are_linted():
    r = lint_app(_app({}))
    assert r["ok"] and r["issues"] == [], r
    assert set(r["files"]) == {"app.py", "app_stage2.py", "schema.py"}


def test_catches_eos_base_index_publish_accumulate_knobs():
    bad = '''\
import drava
STATE = []

def func(frames, base_index):
    for i, raw in enumerate(frames):
        if raw.startswith(b"DRAVA_EOS:"):
            return
        out[base_index + i] = raw
        drava.publish_py(raw)
        STATE.append(raw)
    drava.set_callback_batch(64)

def check(frames, base_index, idx):
    assert (idx == base_index)        # cross-check: allowed
    send(start=base_index)            # positional use: D002

drava.run(func)
'''
    r = lint_app(_app({"app.py": bad}))
    rules = _rules(r)
    for expected in [("D001", "error"), ("D002", "error"), ("D004", "error"),
                     ("D003", "warning"), ("D006", "warning")]:
        assert expected in rules, (expected, r["issues"])
    d002_lines = sorted(i["line"] for i in r["issues"] if i["rule"] == "D002")
    assert d002_lines == [8, 15], d002_lines
    assert not r["ok"]


def test_metrics_log_scraping_warns():
    r = lint_app(_app({"schema.py": SCHEMA + 'PATTERN = r"\\[drava-metrics\\] (.*)"\n'}))
    assert ("D007", "warning") in _rules(r)


def test_seen_mask_guard_and_counters_are_not_flagged():
    guarded = GOOD_STAGE2.replace(
        "def finalize",
        "canvas = None\nseen = None\nn_msgs = 0\n\n\n"
        "def consume(idx, x):\n"
        "    global n_msgs\n"
        "    n_msgs += 1\n"
        "    if seen[idx]:\n        return\n"
        "    canvas[idx] += x\n    seen[idx] = True\n\n\n"
        "def finalize",
    )
    r = lint_app(_app({"app_stage2.py": guarded}))
    assert not any(i["rule"] == "D003" for i in r["issues"]), r["issues"]


def test_last_stage_without_eos_hook_warns():
    r = lint_app(_app({"app_stage2.py": GOOD_STAGE2.replace(", on_end_of_stream=finalize", "")}))
    assert ("D005", "warning") in _rules(r) and r["ok"]


def test_missing_stage_file_is_error():
    d = _app({})
    (d / "app_stage2.py").unlink()  # stage2 falls back to app.py, so remove that too
    (d / "app.py").unlink()
    r = lint_app(d)
    assert ("E001", "error") in _rules(r)


def test_inline_suppression():
    r = lint_app(_app({"app.py": GOOD_STAGE1.replace(
        "        rc = drava.publish_py(encode(start, x * 2))\n"
        "        if rc != drava.DRAVA_SUCCESS:\n            raise RuntimeError(rc)\n",
        "        drava.publish_py(encode(start, x))  # drava-lint: ignore D004\n")}))
    assert r["ok"] and r["issues"] == [], r["issues"]


def test_repo_examples_have_no_unexpected_errors():
    """Known, accepted findings only; a new error in an example fails this test."""
    known = {("ptychonn", "D002")}  # stage1 passes base_index as start=/end=
    for app in sorted(p.parent for p in (_REPO / "examples").glob("*/app.py")):
        for i in lint_app(app)["issues"]:
            if i["level"] == "error":
                assert (app.name, i["rule"]) in known, (app.name, i)


def test_cli_lint_json():
    args = cli.build_parser().parse_args(["lint", str(_app({})), "--json"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 0 and json.loads(buf.getvalue())["ok"]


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
