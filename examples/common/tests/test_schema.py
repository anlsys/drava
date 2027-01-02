"""Unit tests for drava_common.schema and `drava-pipeline validate --json`.

Pure Python; no drava runtime, NATS, or PyYAML required.

Run: python examples/common/tests/test_schema.py
"""
import contextlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_REPO = Path(__file__).resolve().parents[3]
# Keep all scratch inside the repo (see AGENTS.md filesystem rule).
_REPO_TMP = _REPO / ".scratch" / "tests_schema"
_REPO_TMP.mkdir(parents=True, exist_ok=True)

from drava_common import cli  # noqa: E402
from drava_common.schema import (  # noqa: E402
    load_schema,
    validate_against_schema,
    validate_report,
)

GOOD = """
pipeline:
  name: demo
transport:
  type: nats
  nats_url: nats://127.0.0.1:4222
stages:
  - name: stage1
    runtime:
      threads: 4
      callback_batch: 256
    ingress:
      stream: FRAMES
      subject: frames.raw
      durable: s1
    egress:
      stream: OUT
      subject: frames.stage1
  - name: stage2
    ingress:
      stream: OUT
      subject: frames.stage1
      durable: s2
    egress:
      forward_eos: false
"""

FLOW_STYLE = """
pipeline: {name: flow}
transport: {type: nats, nats_url: "nats://127.0.0.1:4222"}
stages:
  - name: stage1
    runtime: {threads: 4, callback_batch: 256}
    ingress: {stream: FRAMES, subject: frames.raw, durable: s1}
    egress:  {stream: OUT, subject: frames.stage1}
  - name: stage2
    runtime: {threads: 2, callback_batch: 64}
    ingress: {stream: OUT, subject: frames.stage1, durable: s2}
    egress:  {forward_eos: false}
"""


def _write(text: str) -> Path:
    f = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, dir=_REPO_TMP)
    f.write(text)
    f.close()
    return Path(f.name)


def _paths(issues):
    return [i["path"] if isinstance(i, dict) else i.path for i in issues]


def test_schema_is_valid_json_with_stage_def():
    schema = load_schema()
    assert schema["type"] == "object"
    assert "stage" in schema["$defs"]


def test_schema_covers_every_runtime_yaml_key():
    """Drift guard: every key the C++ runtime reads must be in the schema."""
    src = (_REPO / "src" / "drava_internal.cc").read_text(encoding="utf-8")
    read = set(re.findall(r'yaml_read_\w+\(\s*(\w+)\s*,\s*"(\w+)"', src))
    assert read, "no yaml_read_* calls found; did the parser change?"
    schema = load_schema()
    stage_props = schema["$defs"]["stage"]["properties"]
    sections = {
        "transport": schema["properties"]["transport"]["properties"],
        "runtime": stage_props["runtime"]["properties"],
        "ingress": stage_props["ingress"]["properties"],
        "egress": stage_props["egress"]["properties"],
        "metrics": stage_props["metrics"]["properties"],
    }
    missing = [f"{sec}.{key}" for sec, key in read if key not in sections.get(sec, {})]
    assert not missing, f"runtime reads keys missing from schema: {missing}"


def test_good_config_has_no_issues():
    r = validate_report(_write(GOOD))
    assert r["ok"], r
    assert r["errors"] == [] and r["warnings"] == [], r
    assert r["stages"] == ["stage1", "stage2"]


def test_flow_style_config_parses_and_validates():
    r = validate_report(_write(FLOW_STYLE))
    assert r["ok"], r
    assert r["pipeline"] == "flow"


def test_wrong_type_reports_json_pointer():
    r = validate_report(_write(GOOD.replace("threads: 4", "threads: four")))
    assert not r["ok"]
    assert "/stages/0/runtime/threads" in _paths(r["errors"]), r


def test_typo_key_warns_with_suggestion():
    r = validate_report(_write(GOOD.replace("callback_batch: 256", "callbak_batch: 256")))
    assert r["ok"], "unknown keys are warnings, not errors"
    w = [x for x in r["warnings"] if x["path"] == "/stages/0/runtime/callbak_batch"]
    assert w and "callback_batch" in w[0]["hint"], r["warnings"]


def test_enum_typo_suggests_value():
    r = validate_report(_write(GOOD.replace("type: nats", "type: natss")))
    assert not r["ok"]
    e = [x for x in r["errors"] if x["path"] == "/transport/type"]
    assert e and '"nats"' in e[0]["hint"], r["errors"]


def test_minimum_violation():
    r = validate_report(_write(GOOD.replace("threads: 4", "threads: 0")))
    assert "/stages/0/runtime/threads" in _paths(r["errors"]), r


def test_missing_stages_is_error():
    issues = validate_against_schema({"transport": {"type": "socket"}})
    assert any("missing required key 'stages'" in i.message for i in issues)


def test_broken_wiring_is_error_with_hint():
    r = validate_report(_write(GOOD.replace("subject: frames.stage1\n  - name", "subject: frames.TYPO\n  - name")))
    assert not r["ok"]
    assert any("broken wiring" in e["message"] and e["hint"] for e in r["errors"]), r


def test_one_thread_with_parallel_callbacks_is_error():
    one = GOOD.replace("threads: 4", "threads: 1")
    assert validate_report(_write(one))["ok"]  # serialized callbacks run on the fetch thread
    bad = validate_report(_write(one.replace("callback_batch: 256", "callback_serialize: false")))
    assert not bad["ok"] and "hangs" in bad["errors"][0]["message"]


def test_missing_file_is_error_not_exception():
    r = validate_report(_REPO_TMP / "does_not_exist.yaml")
    assert not r["ok"] and "not found" in r["errors"][0]["message"]


def test_repo_example_configs_are_valid():
    configs = sorted((_REPO / "examples").glob("*/pipeline.yaml"))
    configs += [_REPO / "tests" / "base_index_ordering.yaml"]
    assert configs
    for c in configs:
        r = validate_report(c)
        assert r["ok"], f"{c}: {r['errors']}"


def test_repo_invalid_transport_fixture_is_rejected():
    r = validate_report(_REPO / "tests" / "transport_invalid.yaml")
    assert not r["ok"]
    assert "/transport/type" in _paths(r["errors"])


def test_cli_validate_json():
    p = _write(GOOD.replace("threads: 4", "threads: four"))
    args = cli.build_parser().parse_args(["validate", str(p), "--json"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 1
    report = json.loads(buf.getvalue())
    assert report["ok"] is False
    assert report["errors"][0]["path"] == "/stages/0/runtime/threads"


def test_cli_schema_prints_json():
    args = cli.build_parser().parse_args(["schema"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert args.func(args) == 0
    assert json.loads(buf.getvalue())["title"] == "Drava pipeline.yaml"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
