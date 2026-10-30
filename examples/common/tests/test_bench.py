"""Tests for bench/remote helpers. Nothing here starts nats, stages, or ssh.

Run: python examples/common/tests/test_bench.py
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
_REPO_TMP = _REPO / ".scratch" / "tests_bench"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import cli  # noqa: E402
from drava_common.bench import (  # noqa: E402
    BenchError,
    BenchOptions,
    apply_sets,
    build_result,
    default_publisher_cmd,
    default_stage_cmd,
    dump_yaml,
    nats_config_text,
    read_eos_record,
    run_bench,
    set_path,
)
from drava_common.config import load_yaml  # noqa: E402
from drava_common.remote import RemoteOptions, plan, repo_root  # noqa: E402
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


def test_cli_forwards_bench_flags_and_rejects_unknown_executor():
    args = cli.build_parser().parse_args([
        "bench", str(PTYCHONN), "--set", "a.b=1", "--app-cmd", "stage1=python app.py",
        "--timeout", "60", "--executor", "ssh:jlse"])
    fwd = cli._bench_forward_args(args)
    assert fwd[:4] == ["--app-cmd", "stage1=python app.py", "--set", "a.b=1"]
    assert "--timeout" in fwd and "--executor" not in fwd
    bad = cli.build_parser().parse_args(["bench", str(PTYCHONN), "--executor", "slurm"])
    with contextlib.redirect_stderr(io.StringIO()):
        assert bad.func(bad) == 2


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
