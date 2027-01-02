"""``drava-pipeline`` — a small launcher/validator/scaffolder for Drava pipelines.

This is the numaflow-like front door for the examples. Instead of opening N
terminals and exporting ``DRAVA_STAGE_NAME`` by hand for each stage, you point
this at a ``pipeline.yaml`` and it:

- validates the config (wiring between stages, EOS forwarding, required fields);
- launches one process per stage with ``DRAVA_STAGE_CONFIG``/``DRAVA_STAGE_NAME``
  set correctly (downstream stages first, so they are listening before upstream
  stages produce);
- streams their output and shuts them all down together on Ctrl-C or failure.

It launches only the runtime stages. Data sources (publishers) stay separate,
matching the runtime's design: the publisher is not the runtime.

Usage:
    drava-pipeline validate pipeline.yaml [--json]
    drava-pipeline schema
    drava-pipeline lint APPDIR [--json]
    drava-pipeline oracle OUTPUTS REFERENCE [--task task.yaml] [--json]
    drava-pipeline bench APPDIR [--set KEY=VALUE ...] [--executor local|ssh:HOST [--remote-node NODE]] [--budget N]
    drava-pipeline tune APPDIR --space space.yaml [--policy ytopt|random|grid] [--budget N]
    drava-pipeline status APPDIR [--json]
    drava-pipeline run pipeline.yaml [--app-cmd stage1=python app.py ...]
    drava-pipeline new-app NAME [--dir DIR] [--stages N]

Run as a module if not installed on PATH:
    python -m drava_common.cli run pipeline.yaml
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import (
    PipelineConfig,
    PipelineConfigError,
    load_pipeline_config,
    validate_pipeline,
)


# --------------------------------------------------------------------------- #
# validate
# --------------------------------------------------------------------------- #
def cmd_validate(args) -> int:
    from .schema import Issue, validate_report

    report = validate_report(args.config)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if not report["ok"]:
        for e in report["errors"]:
            print(f"INVALID: {Issue(**e)}", file=sys.stderr)
        for w in report["warnings"]:
            print(f"    {Issue(**w)}", file=sys.stderr)
        return 1
    print(
        f"OK: {report['path']} — pipeline '{report['pipeline']}', "
        f"transport={report['transport']}"
    )
    print(f"    stages: {' -> '.join(report['stages'])}")
    for w in report["warnings"]:
        print(f"    {Issue(**w)}")
    return 0


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #
def cmd_schema(args) -> int:
    from .schema import load_schema

    print(json.dumps(load_schema(), indent=2))
    return 0


# --------------------------------------------------------------------------- #
# lint / oracle
# --------------------------------------------------------------------------- #
def cmd_lint(args) -> int:
    from .lint import LintIssue, lint_app

    report = lint_app(args.app_dir)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{'OK' if report['ok'] else 'FAIL'}: {report['app_dir']}")
        for n in report["notes"]:
            print(f"    note: {n}")
        for i in report["issues"]:
            print(f"    {LintIssue(**i)}")
    return 0 if report["ok"] else 1


def cmd_oracle(args) -> int:
    from .config import load_yaml
    from .oracle import compare_files

    spec: dict = {}
    if args.task:
        spec = dict(load_yaml(args.task).get("oracle") or {})
    for key in ("mode", "rtol", "atol", "threshold"):
        val = getattr(args, key)
        if val is not None:
            spec[key] = val
    report = compare_files(args.outputs, args.reference, spec)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{'PASS' if report['pass'] else 'FAIL'}: mode={report['mode']}")
        for e in report["errors"]:
            print(f"    error: {e}")
        for name, rec in report["per_output"].items():
            extras = {k: v for k, v in rec.items() if k not in ("passed", "shape", "ref_shape")}
            print(f"    {'ok ' if rec['passed'] else 'BAD'} {name}: {extras}")
    return 0 if report["pass"] else 1


# --------------------------------------------------------------------------- #
# bench
# --------------------------------------------------------------------------- #
def _parse_env(pairs: list[str]) -> dict[str, str]:
    from .bench import BenchError

    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise BenchError(f"--env expects KEY=VALUE, got {pair!r}")
        k, v = pair.split("=", 1)
        out[k.strip()] = v
    return out


def _bench_forward_args(args, sets=(), env=None) -> list[str]:
    """Flags for the remote `bench --executor local`."""
    out: list[str] = []
    if args.config:
        out += ["--config", args.config]
    if args.publisher:
        out += ["--publisher", args.publisher]
    for item in args.app_cmd:
        out += ["--app-cmd", item]
    for item in [*args.set, *sets]:
        out += ["--set", item]
    for k, v in {**_parse_env(args.env), **(env or {})}.items():
        out += ["--env", f"{k}={v}"]
    if args.timeout:
        out += ["--timeout", str(args.timeout)]
    out += ["--ready-timeout", str(args.ready_timeout)]
    if args.reuse_nats:
        out.append("--reuse-nats")
    if args.nats_command != "nats-server":
        out += ["--nats-command", args.nats_command]
    if args.nodes:
        out += ["--nodes", args.nodes]
    if getattr(args, "oracle", ""):
        out += ["--oracle", args.oracle]
    return out


def _executor_label(args) -> str:
    if args.executor.startswith("ssh:") and args.remote_node:
        return f"{args.executor}/{args.remote_node}"
    return args.executor


def _remote_options(args):
    from .remote import RemoteOptions

    return RemoteOptions(host=args.executor[4:], node=args.remote_node, remote_repo=args.remote_repo,
                         setup=args.remote_setup, sync=not args.no_sync)


def _ledger_path(args):
    from .ledger import default_path

    if args.no_ledger:
        return None
    return Path(args.ledger) if args.ledger else default_path(args.app_dir)


def _make_runner(args, source: str = "bench", budget=None):
    """runner(sets, env, run_dir) -> result.json dict, for the chosen executor.

    Each run is checked against the budget and appended to the ledger.
    """
    from . import ledger
    from .bench import BenchError, BenchOptions, run_bench

    app = Path(args.app_dir)
    base_env = _parse_env(args.env)
    path = _ledger_path(args)
    if path is not None:
        ledger.check_budget(path, budget)  # refuse before any ssh
    if args.executor.startswith("ssh:"):
        from .remote import preflight, run_remote

        ropts = _remote_options(args)
        preflight(ropts)

        def once(sets, env, run_dir):
            return run_remote(ropts, app, [*_bench_forward_args(args, sets, env), "--no-ledger"])
    elif args.executor == "local":
        if args.remote_node:
            raise BenchError("--remote-node needs --executor ssh:HOST")
        if os.getenv("DRAVA_REMOTE_ONLY", "") not in ("", "0"):
            raise BenchError("runs on this machine are turned off (DRAVA_REMOTE_ONLY); pass --executor ssh:HOST")

        def once(sets, env, run_dir):
            run_dir = run_dir or getattr(args, "run_dir", "") or None
            return run_bench(BenchOptions(
                app_dir=app,
                config=Path(args.config) if args.config else None,
                publisher=args.publisher.split() if args.publisher else None,
                app_cmds=_parse_app_cmd_overrides(args.app_cmd),
                sets=[*args.set, *sets],
                env={**base_env, **env},
                run_dir=Path(run_dir) if run_dir else None,
                timeout_s=args.timeout,
                ready_timeout_s=args.ready_timeout,
                reuse_nats=args.reuse_nats,
                nats_command=args.nats_command,
                nodes=[n.strip() for n in args.nodes.split(",") if n.strip()],
                oracle=args.oracle or None,
            ))
    else:
        raise BenchError(f"unknown executor {args.executor!r} (use local or ssh:HOST)")

    def run(sets, env, run_dir=None):
        if path is None:
            return once(sets, env, run_dir)
        with ledger.locked(path):
            ledger.check_budget(path, budget)
            result = once(sets, env, run_dir)
            ledger.append(path, ledger.make_record(
                result, app_dir=app, source=source, executor=_executor_label(args),
                sets=[*args.set, *sets], env={**base_env, **env}))
        return result
    return run


def cmd_bench(args) -> int:
    from .bench import BenchError, summary
    from .ledger import BudgetExhausted, env_budget

    try:
        budget = args.budget if args.budget is not None else env_budget()
        result = _make_runner(args, "bench", budget)([], {}, None)
    except BudgetExhausted as exc:
        print(f"bench: {exc}", file=sys.stderr)
        return 3
    except BenchError as exc:
        print(f"bench: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2) if args.json else summary(result))
    return 0 if result["status"] == "ok" else 1


def _tune_remote(args, budget: int, path) -> dict:
    """Run the whole search on the remote node, copy it back, add its runs to the ledger."""
    import datetime as dt

    from . import ledger
    from .bench import BenchError
    from .remote import preflight, run_remote_tune

    ropts = _remote_options(args)
    preflight(ropts)
    name = Path(args.out_dir).name if args.out_dir else f"{dt.datetime.now():%Y%m%d_%H%M%S}_{args.policy}"
    fwd = ["--policy", args.policy, "--budget", str(budget), "--seed", str(args.seed),
           "--initial-points", str(args.initial_points)]
    if args.objective:
        fwd += ["--objective", args.objective]
    if args.goal:
        fwd += ["--goal", args.goal]
    rc, out = run_remote_tune(ropts, Path(args.app_dir), Path(args.space), [*fwd, *_bench_forward_args(args)], name)
    if path is not None:
        app = Path(args.app_dir)
        for rec in ledger.read(out / "ledger.jsonl"):
            rec.update(app=str(app.resolve()), app_hash=ledger.app_hash(app), executor=_executor_label(args),
                       remote_run_dir=rec.get("run_dir"),
                       run_dir=str(out / "runs" / Path(rec.get("run_dir") or "").name))
            ledger.append(path, rec)
    summary_file = out / "summary.json"
    if not summary_file.is_file():
        raise BenchError(f"remote tune rc={rc}; no summary.json in {out}")
    s = json.loads(summary_file.read_text(encoding="utf-8"))
    s["out_dir"] = str(out)
    return s


def cmd_tune(args) -> int:
    from . import ledger
    from .bench import BenchError
    from .tune import TuneError, load_space, run_tune

    try:
        space = load_space(args.space, objective=args.objective or None, goal=args.goal or None)
        path = _ledger_path(args)
        cap = ledger.env_budget()
        left = ledger.remaining(path, cap) if path is not None else None
        budget = args.budget if left is None else min(args.budget, left)
        if budget <= 0:
            raise ledger.BudgetExhausted(f"budget used up: {cap} runs already in {path}")
        if args.executor.startswith("ssh:"):
            s = _tune_remote(args, budget, path)
        else:
            runner = _make_runner(args, f"tune:{args.policy}", cap)
            s = run_tune(Path(args.app_dir), space, args.policy, budget, runner, seed=args.seed,
                         initial_points=args.initial_points,
                         out_dir=Path(args.out_dir) if args.out_dir else None)
    except ledger.BudgetExhausted as exc:
        print(f"tune: {exc}", file=sys.stderr)
        return 3
    except (BenchError, TuneError) as exc:
        print(f"tune: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(s, indent=2))
    else:
        best = s["best"]
        print(f"\n{s['ok']}/{s['evals']} runs ok, search took {s['search_wall_s']:.0f}s -> {s['out_dir']}")
        if best:
            print(f"best {s['objective']}={best['objective']:.4g} at eval {best['eval']}: {best['params']}")
    return 0 if s["best"] else 1


def cmd_status(args) -> int:
    from .bench import BenchError
    from .ledger import env_budget
    from .status import format_status, status_report

    try:
        budget = args.budget if args.budget is not None else env_budget()
    except BenchError as exc:
        print(f"status: {exc}", file=sys.stderr)
        return 2
    rep = status_report(args.app_dir, ledger_path=args.ledger or None, budget=budget)
    print(json.dumps(rep, indent=2) if args.json else format_status(rep))
    return 0 if rep["ok"] else 1


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def _default_app_cmd(stage_name: str, workdir: Path) -> list[str]:
    """Guess the per-stage command, resolving files against ``workdir``.

    stage1 -> ``app.py``; stageN -> ``app_stageN.py`` if it exists in workdir,
    else ``app.py``. Existence is checked in ``workdir`` (where the stage
    subprocess runs), not the launcher's CWD.
    """
    if stage_name != "stage1" and (workdir / f"app_{stage_name}.py").is_file():
        return [sys.executable, f"app_{stage_name}.py"]
    return [sys.executable, "app.py"]


def _parse_app_cmd_overrides(pairs: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"--app-cmd expects stage=command, got: {pair!r}")
        stage, cmd = pair.split("=", 1)
        out[stage.strip()] = cmd.strip().split()
    return out


def _stream(proc: subprocess.Popen, prefix: str):
    for line in proc.stdout:  # type: ignore[union-attr]
        sys.stdout.write(f"[{prefix}] {line}")
        sys.stdout.flush()


def _parse_nats_host_port(nats_url: str):
    hostport = nats_url.replace("nats://", "").rsplit("/", 1)[0]
    host, _, port = hostport.partition(":")
    host = host or "127.0.0.1"
    if host in ("0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    return host, int(port or "4222")


def _nats_reachable(nats_url: str, timeout_s: float = 1.0) -> bool:
    import socket

    host, port = _parse_nats_host_port(nats_url)
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _start_nats(nats_command: str, nats_config: str, nats_url: str):
    """Start a local nats-server with JetStream enabled. Returns (proc, logfile)."""
    _host, port = _parse_nats_host_port(nats_url)
    if nats_config:
        cmd = [nats_command, "-c", nats_config]
    else:
        cmd = [nats_command, "-js", "-p", str(port)]
    print(f"[drava-pipeline] starting nats-server: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    t = threading.Thread(target=_stream, args=(proc, "nats"), daemon=True)
    t.start()
    return proc


def _wait_nats(nats_url: str, timeout_s: float = 20.0) -> bool:
    end = time.time() + timeout_s
    while time.time() < end:
        if _nats_reachable(nats_url, timeout_s=0.5):
            return True
        time.sleep(0.2)
    return False


def cmd_run(args) -> int:
    try:
        cfg = load_pipeline_config(args.config)
        warnings = validate_pipeline(cfg)
    except PipelineConfigError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)

    overrides = _parse_app_cmd_overrides(args.app_cmd)
    workdir = Path(args.workdir).resolve() if args.workdir else cfg.path.parent
    cfg_abs = str(cfg.path.resolve())

    # For the NATS transport, ensure a server is reachable before launching
    # stages (they FATAL-exit on connect failure). Optionally start one.
    nats_proc = None
    if cfg.transport_type == "nats":
        if args.start_nats:
            nats_proc = _start_nats(args.nats_command, args.nats_config, cfg.nats_url)
            if not _wait_nats(cfg.nats_url):
                print(
                    f"[drava-pipeline] nats-server did not become reachable at "
                    f"{cfg.nats_url}",
                    file=sys.stderr,
                )
                nats_proc.send_signal(signal.SIGINT)
                return 1
            print(f"[drava-pipeline] nats ready ({cfg.nats_url})")
        elif not _nats_reachable(cfg.nats_url):
            print(
                f"[drava-pipeline] no NATS server reachable at {cfg.nats_url}. "
                f"Start one (e.g. `nats-server -js`) or pass --start-nats.",
                file=sys.stderr,
            )
            return 1

    # Launch downstream stages first so they are listening before upstream
    # stages start emitting.
    launch_order = list(reversed(cfg.stages))
    procs: list[tuple[str, subprocess.Popen]] = []
    threads: list[threading.Thread] = []

    def shutdown():
        for _name, p in procs:
            if p.poll() is None:
                try:
                    p.send_signal(signal.SIGINT)
                except Exception:
                    pass
        for _name, p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()

    try:
        for stage in launch_order:
            cmd = overrides.get(stage.name, _default_app_cmd(stage.name, workdir))
            env = dict(os.environ)
            env["DRAVA_STAGE_CONFIG"] = cfg_abs
            env["DRAVA_STAGE_NAME"] = stage.name
            print(f"[drava-pipeline] launching stage '{stage.name}': {' '.join(cmd)}")
            p = subprocess.Popen(
                cmd,
                cwd=str(workdir),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            procs.append((stage.name, p))
            t = threading.Thread(target=_stream, args=(p, stage.name), daemon=True)
            t.start()
            threads.append(t)

        print("[drava-pipeline] all stages launched; Ctrl-C to stop.")
        if args.publisher:
            print(f"[drava-pipeline] launching publisher: {args.publisher}")
            penv = dict(os.environ)
            penv["DRAVA_STAGE_CONFIG"] = cfg_abs
            pub = subprocess.Popen(
                args.publisher.split(),
                cwd=str(workdir),
                env=penv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            procs.append(("publisher", pub))
            t = threading.Thread(target=_stream, args=(pub, "publisher"), daemon=True)
            t.start()
            threads.append(t)

        # Monitor: report each process's exit exactly once. If any *stage* exits
        # (for any reason), the pipeline is broken — tear everything down. The
        # publisher exiting is normal (it finishes its data), so we wait for the
        # stages to drain after it does.
        stage_names = {s.name for s in cfg.stages}
        reported: set[str] = set()
        rc = 0
        while True:
            for n, p in procs:
                code = p.poll()
                if code is not None and n not in reported:
                    reported.add(n)
                    if code != 0:
                        print(
                            f"[drava-pipeline] '{n}' exited rc={code}",
                            file=sys.stderr,
                        )
                        rc = rc or code
                    else:
                        print(f"[drava-pipeline] '{n}' finished ok")

            # A stage dying is fatal: stop the whole pipeline now.
            stage_died = any(
                n in stage_names and p.poll() not in (None, 0) for n, p in procs
            )
            if stage_died:
                print(
                    "[drava-pipeline] a stage exited abnormally; shutting down.",
                    file=sys.stderr,
                )
                break

            # Otherwise stop once every process has exited (clean completion).
            if all(p.poll() is not None for _n, p in procs):
                break

            time.sleep(0.3)
        return rc
    except KeyboardInterrupt:
        print("\n[drava-pipeline] interrupted; shutting down stages...")
        return 130
    finally:
        shutdown()
        if nats_proc is not None and nats_proc.poll() is None:
            print("[drava-pipeline] stopping nats-server")
            try:
                nats_proc.send_signal(signal.SIGINT)
                nats_proc.wait(timeout=5)
            except Exception:
                nats_proc.kill()


# --------------------------------------------------------------------------- #
# new-app (scaffolder)
# --------------------------------------------------------------------------- #
_APP_TEMPLATE = '''import drava


def func(frames, base_index):
    """Process one batch of raw frame payloads.

    frames: list[bytes] (the runtime already stripped the EOS marker).
    base_index: global index of frames[0] across the whole stream.
    """
    for i, raw in enumerate(frames):
        # TODO: decode `raw`, run your computation.
        # Transform stages publish downstream with drava.publish_py(result).
        pass


drava.run(func)
'''

_APP_TERMINAL_TEMPLATE = '''import drava

STAGE_NAME = __STAGE__


def func(frames, base_index):
    for raw in frames:
        # TODO: accumulate / process results.
        pass


def finalize(expected_frames):
    # Runs once, after all callbacks drain. Write your final output here.
    print(f"[{STAGE_NAME}-final] frames={expected_frames}")


drava.run(func, on_end_of_stream=finalize)
'''

_PIPELINE_TEMPLATE = """pipeline:
  name: {name}

transport:
  type: nats
  nats_url: nats://127.0.0.1:4222

publisher:
  synthetic: true
  num_frames: 1000
  rate_hz: 1000

stages:
{stages}
"""

_STAGE_TEMPLATE = """  - name: {name}
    runtime:
      threads: 4
      callback_batch: 256
    ingress:
      stream: {in_stream}
      subject: {in_subject}
      durable: {name}_durable
      fetch_batch: 256
      fetch_timeout_ms: 200
{egress}"""


def _stage_block(index: int, total: int, name: str) -> str:
    in_stream = "FRAMES" if index == 0 else f"STAGE{index}_OUT"
    in_subject = "frames.raw" if index == 0 else f"frames.stage{index}"
    if index == total - 1:
        egress = "    egress:\n      forward_eos: false\n"
    else:
        egress = (
            "    egress:\n"
            f"      stream: STAGE{index + 1}_OUT\n"
            f"      subject: frames.stage{index + 1}\n"
        )
    return _STAGE_TEMPLATE.format(
        name=name, in_stream=in_stream, in_subject=in_subject, egress=egress
    )


def cmd_new_app(args) -> int:
    base = Path(args.dir or f"examples/{args.name}").resolve()
    if base.exists() and any(base.iterdir()):
        print(f"refusing to scaffold into non-empty dir: {base}", file=sys.stderr)
        return 1
    base.mkdir(parents=True, exist_ok=True)

    n = max(1, args.stages)
    stage_names = [f"stage{i + 1}" for i in range(n)]
    stages_yaml = "\n".join(_stage_block(i, n, sn) for i, sn in enumerate(stage_names))
    (base / "pipeline.yaml").write_text(
        _PIPELINE_TEMPLATE.format(name=args.name, stages=stages_yaml),
        encoding="utf-8",
    )

    # stage1 app.py; extra stages get app_stageN.py; last stage is terminal.
    for i, sn in enumerate(stage_names):
        terminal = i == n - 1
        if terminal:
            body = _APP_TERMINAL_TEMPLATE.replace("__STAGE__", repr(sn))
        else:
            body = _APP_TEMPLATE
        fname = "app.py" if sn == "stage1" else f"app_{sn}.py"
        (base / fname).write_text(body, encoding="utf-8")

    print(f"scaffolded '{args.name}' in {base}")
    print("  files: pipeline.yaml, " + ", ".join(
        "app.py" if sn == "stage1" else f"app_{sn}.py" for sn in stage_names
    ))
    print(f"  validate: drava-pipeline validate {base / 'pipeline.yaml'}")
    print(f"  run:      drava-pipeline run {base / 'pipeline.yaml'}")
    return 0


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="drava-pipeline",
        description="Validate, run, or scaffold Drava pipelines.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    v = sub.add_parser("validate", help="Validate a pipeline.yaml (schema + wiring).")
    v.add_argument("config", help="Path to pipeline.yaml")
    v.add_argument("--json", action="store_true", help="Machine-readable report.")
    v.set_defaults(func=cmd_validate)

    sc = sub.add_parser("schema", help="Print the pipeline.yaml JSON Schema.")
    sc.set_defaults(func=cmd_schema)

    li = sub.add_parser("lint", help="Static checks for an app dir (EOS, base_index, idempotency, ...).")
    li.add_argument("app_dir", help="App directory containing pipeline.yaml")
    li.add_argument("--json", action="store_true", help="Machine-readable report.")
    li.set_defaults(func=cmd_lint)

    orc = sub.add_parser("oracle", help="Compare outputs.npz against a reference outputs.npz.")
    orc.add_argument("outputs", help="outputs.npz (or dir containing it) from the pipeline")
    orc.add_argument("reference", help="reference outputs.npz (or dir) from the original code")
    orc.add_argument("--task", default="", help="task.yaml whose 'oracle:' block is the spec")
    orc.add_argument("--mode", default=None, choices=["exact", "allclose", "psnr", "accuracy"])
    orc.add_argument("--rtol", type=float, default=None)
    orc.add_argument("--atol", type=float, default=None)
    orc.add_argument("--threshold", type=float, default=None)
    orc.add_argument("--json", action="store_true", help="Machine-readable report.")
    orc.set_defaults(func=cmd_oracle)

    def run_args(p):
        p.add_argument("app_dir", help="App directory")
        p.add_argument("--config", default="", help="Pipeline file (default: APP/pipeline.yaml)")
        p.add_argument("--publisher", default="", help="Publisher command (default: publisher_jetstream.py)")
        p.add_argument("--app-cmd", action="append", default=[], metavar="STAGE=CMD")
        p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                       help="Override a config value, e.g. stages.stage1.runtime.threads=8")
        p.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                       help="Extra env var for stages and publisher, e.g. DRAVA_INFER_BATCH=256")
        p.add_argument("--timeout", type=float, default=None,
                       help="Seconds to wait for EOS after the publisher exits (default: benchmark.app_timeout_s)")
        p.add_argument("--ready-timeout", type=float, default=300.0, help="Seconds to wait for stages to be ready")
        p.add_argument("--reuse-nats", action="store_true", help="Use a running nats-server")
        p.add_argument("--nats-command", default="nats-server")
        p.add_argument("--executor", default="local", help="local (default) or ssh:HOST")
        p.add_argument("--remote-node", default="",
                       help="With ssh:HOST, run on this node (e.g. one held by a job), reached from HOST")
        p.add_argument("--nodes", default="", metavar="A,B",
                       help="Nodes that `node: 0`, `node: 1`, ... mean in a stage's config. "
                            "List the node bench runs on first")
        p.add_argument("--remote-repo", default="~/drava", help="Drava checkout on the remote host")
        p.add_argument("--remote-setup", default="", help="Remote script to source first (modules, venv)")
        p.add_argument("--no-sync", action="store_true", help="Don't copy the app to the remote host")
        p.add_argument("--oracle", default="", metavar="REF",
                       help="Compare outputs with REF (from the app's reference.py; relative to APP, "
                            "on the machine that runs the pipeline)")
        p.add_argument("--ledger", default="",
                       help="Run ledger (default: $DRAVA_LEDGER or APP/drava_runs/ledger.jsonl)")
        p.add_argument("--no-ledger", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--json", action="store_true", help="Print JSON")

    b = sub.add_parser("bench", help="Run a pipeline once and write result.json.")
    run_args(b)
    b.add_argument("--run-dir", default="", help="Output dir (default: APP/drava_runs/<stamp>)")
    b.add_argument("--budget", type=int, default=None,
                   help="Refuse to run once the ledger holds N runs (default: $DRAVA_BUDGET)")
    b.set_defaults(func=cmd_bench)

    t = sub.add_parser("tune", help="Search settings with ytopt, random, or grid (one bench per config).")
    run_args(t)
    t.add_argument("--space", required=True, help="Search space file (see drava_common/tune.py)")
    t.add_argument("--policy", default="ytopt", choices=["ytopt", "random", "grid"])
    t.add_argument("--budget", type=int, default=64,
                   help="Number of runs (default 64); never past $DRAVA_BUDGET runs in the ledger")
    t.add_argument("--initial-points", type=int, default=12, help="ytopt random starts (default 12)")
    t.add_argument("--seed", type=int, default=2345)
    t.add_argument("--objective", default="", help="Override the space file objective")
    t.add_argument("--goal", default="", choices=["", "min", "max"])
    t.add_argument("--out-dir", default="", help="Output dir (default: APP/drava_tune/<stamp>_<policy>)")
    t.set_defaults(func=cmd_tune)

    st = sub.add_parser("status", help="Which checks an app passed: validate, lint, bench, oracle.")
    st.add_argument("app_dir", help="App directory")
    st.add_argument("--ledger", default="", help="Run ledger (default: $DRAVA_LEDGER or APP/drava_runs/ledger.jsonl)")
    st.add_argument("--budget", type=int, default=None, help="Run budget to report (default: $DRAVA_BUDGET)")
    st.add_argument("--json", action="store_true", help="Machine-readable report.")
    st.set_defaults(func=cmd_status)

    r = sub.add_parser("run", help="Launch every stage of a pipeline.")
    r.add_argument("config", help="Path to pipeline.yaml")
    r.add_argument(
        "--app-cmd",
        action="append",
        default=[],
        metavar="STAGE=CMD",
        help="Override the command for a stage, e.g. stage1='python app.py'.",
    )
    r.add_argument(
        "--publisher",
        default="",
        help="Optional publisher command to launch after stages are up.",
    )
    r.add_argument(
        "--workdir",
        default="",
        help="Directory to launch stage commands in (default: config's dir).",
    )
    r.add_argument(
        "--start-nats",
        action="store_true",
        help="Start (and stop) a local nats-server -js for the NATS transport.",
    )
    r.add_argument(
        "--nats-command",
        default="nats-server",
        help="nats-server executable used with --start-nats (default: nats-server).",
    )
    r.add_argument(
        "--nats-config",
        default="",
        help="Optional nats-server config file for --start-nats (else -js -p PORT).",
    )
    r.set_defaults(func=cmd_run)

    na = sub.add_parser("new-app", help="Scaffold a new example app.")
    na.add_argument("name", help="App name (used for the dir and pipeline name).")
    na.add_argument("--dir", default="", help="Target dir (default: examples/NAME).")
    na.add_argument("--stages", type=int, default=1, help="Number of stages.")
    na.set_defaults(func=cmd_new_app)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
