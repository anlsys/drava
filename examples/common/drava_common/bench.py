"""Run a pipeline once and write result.json.

Starts a fresh nats-server, the stages (downstream first), then the publisher.
The run is done when every stage has written its EOS metrics record; the
runtime writes that record after the on_end_of_stream hook, so terminal
outputs are complete by then. Stages never exit on their own with NATS, so
they are stopped afterwards. Stages can run on other nodes (see nodes.py);
nats-server and the publisher always run here.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import latency, node_agent, nodes
from .config import _coerce_scalar, load_yaml
from .schema import validate_report

EOS_REASONS = ("rx_eos", "tx_eos")
RUNS_DIRNAME = "drava_runs"
_LOGIN_RE = re.compile(r"login", re.I)
# Readiness is the runtime's "JetStream ready:" INFO line, printed only at
# xkrt verbosity >= 3. 4 matches benchmark_two_stages.py.
DEFAULT_ENV = {"XKAAPI_VERBOSE": "4"}
NATS_PENDING_BYTES = 64 * 2**20


@dataclass
class BenchOptions:
    app_dir: Path
    config: Optional[Path] = None
    publisher: Optional[list[str]] = None
    app_cmds: dict[str, list[str]] = field(default_factory=dict)
    sets: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    run_dir: Optional[Path] = None
    timeout_s: Optional[float] = None
    ready_timeout_s: float = 300.0
    reuse_nats: bool = False
    nats_command: str = "nats-server"
    python: str = sys.executable
    startup_retries: int = 3
    nodes: list[str] = field(default_factory=list)  # what ``node: 0``, ``node: 1``... mean
    oracle: Optional[str] = None   # reference outputs; relative paths are from app_dir


class BenchError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def set_path(cfg: dict, dotted: str, value) -> None:
    """Set e.g. ``stages.stage1.runtime.threads`` or ``publisher.rate_hz``.

    After ``stages`` the next part is a stage name or index.
    """
    parts = dotted.split(".")
    node = cfg
    i = 0
    while i < len(parts) - 1:
        key = parts[i]
        if key == "stages":
            stages = node.setdefault("stages", [])
            sel = parts[i + 1]
            match = [s for s in stages if str(s.get("name")) == sel]
            if match:
                node = match[0]
            elif sel.isdigit() and int(sel) < len(stages):
                node = stages[int(sel)]
            else:
                raise BenchError(f"--set {dotted}: no stage '{sel}'")
            i += 2
            continue
        nxt = node.get(key)
        if not isinstance(nxt, dict):
            nxt = node[key] = {}
        node = nxt
        i += 1
    if i != len(parts) - 1:
        raise BenchError(f"--set {dotted}: path must end with a key")
    node[parts[-1]] = value


def apply_sets(raw: dict, sets: list[str]) -> dict:
    cfg = copy.deepcopy(raw)
    for item in sets:
        if "=" not in item:
            raise BenchError(f"--set expects KEY=VALUE, got {item!r}")
        key, val = item.split("=", 1)
        set_path(cfg, key.strip(), _coerce_scalar(val))
    return cfg


def _scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v))


def dump_yaml(data, indent: int = 0) -> str:
    """Block-style YAML for the pipeline schema (readable by the fallback parser too)."""
    pad = " " * indent
    out = []
    for key, val in data.items():
        if isinstance(val, dict):
            out.append(f"{pad}{key}:")
            out.append(dump_yaml(val, indent + 2))
        elif isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
            out.append(f"{pad}{key}:")
            for item in val:
                first = True
                for k, v in item.items():
                    lead = f"{pad}  - " if first else f"{pad}    "
                    first = False
                    if isinstance(v, dict):
                        out.append(f"{lead}{k}:")
                        out.append(dump_yaml(v, indent + 6))
                    else:
                        out.append(f"{lead}{k}: {_scalar(v)}")
        elif isinstance(val, list):
            out.append(f"{pad}{key}: [{', '.join(_scalar(x) for x in val)}]")
        else:
            out.append(f"{pad}{key}: {_scalar(val)}")
    return "\n".join(line for line in out if line)


def looks_like_login(hostname: str) -> bool:
    return bool(_LOGIN_RE.search(hostname.split(".")[0]))


def nats_host_port(url: str) -> tuple[str, int]:
    hostport = url.replace("nats://", "").rsplit("/", 1)[0]
    host, _, port = hostport.partition(":")
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    return host, int(port or 4222)


def nats_config_text(template: Optional[str], port: int, store_dir: Path) -> str:
    """nats-server config for one run: the app's nats.conf (if any) with our port and store."""
    lines = []
    for line in (template or "").splitlines():
        key = line.strip().split(":", 1)[0].split("=", 1)[0].strip()
        if key in ("port", "store_dir"):
            continue
        lines.append(line)
    text = "\n".join(lines).strip()
    store = json.dumps(str(store_dir))
    block = re.compile(r"jetstream\s*[:=]?\s*\{")
    if block.search(text):
        text = block.sub(lambda m: f"{m.group(0)}\n    store_dir: {store}", text, count=1)
    else:
        text += f"\njetstream {{\n    store_dir: {store}\n}}"
    return f"port: {port}\n{text.strip()}\n"


def default_stage_cmd(stage: str, app: Path, python: str) -> list[str]:
    f = app / f"app_{stage}.py"
    return [python, f.name if stage != "stage1" and f.is_file() else "app.py"]


def default_publisher_cmd(app: Path, python: str) -> list[str]:
    for name in ("publisher_jetstream.py", "publisher.py"):
        if (app / name).is_file():
            return [python, name]
    raise BenchError(f"no publisher found in {app}; pass --publisher CMD")


def is_eos_record(obj: dict, stage: str) -> bool:
    return obj.get("reason") in EOS_REASONS and obj.get("stage", stage) == stage


def read_eos_record(path: Path, stage: str) -> Optional[dict]:
    """Last EOS metrics record for ``stage`` in a runtime JSONL file, if any."""
    if not path.is_file():
        return None
    rec = None
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if is_eos_record(obj, stage):
            rec = obj
    return rec


def link_counts(stage_names: list[str], records: dict) -> list[dict]:
    """Messages each stage sent downstream vs. messages the next stage received."""
    out = []
    for a, b in zip(stage_names, stage_names[1:]):
        ra, rb = records.get(a) or {}, records.get(b) or {}
        if "tx_msgs" in ra and "rx_items" in rb:
            # tx_msgs counts the forwarded EOS marker; rx_items does not.
            out.append({"from": a, "to": b, "sent": int(ra["tx_msgs"]) - 1, "received": int(rb["rx_items"])})
    return out


def fetch_overflow(cfg: dict, records: dict) -> list[str]:
    """Stages whose fetches can hold more than nats.c keeps pending; the rest is dropped."""
    out = []
    for stage in cfg.get("stages") or []:
        rec, n = records.get(stage.get("name")) or {}, (stage.get("ingress") or {}).get("fetch_batch")
        if n and rec.get("rx_items") and rec.get("rx_bytes"):
            size = rec["rx_bytes"] / rec["rx_items"]
            if int(n) * size >= NATS_PENDING_BYTES:
                out.append(f"{stage['name']}: fetch_batch {n} x {size / 2**20:.2f} MB per message is over the "
                           f"64 MB NATS keeps, so messages are dropped; lower fetch_batch")
    return out


def oracle_reference(app: Path, ref: str) -> Path:
    """The reference dir or file, checked before anything is started."""
    path = app / Path(ref).expanduser()
    if not (path / "outputs.npz" if path.is_dir() else path).is_file():
        raise BenchError(f"--oracle: no reference at {path}; make it with the app's reference.py")
    return path


def oracle_spec(app: Path) -> dict:
    """task.yaml's ``oracle:`` block. Its ``env`` is set for graded runs only."""
    task = app / "task.yaml"
    return dict(load_yaml(task).get("oracle") or {}) if task.is_file() else {}


def grade(app: Path, run_dir: Path, ref: Path) -> dict:
    """Compare the run's outputs with the reference."""
    from .oracle import compare_files

    spec = oracle_spec(app)
    outputs = run_dir / "outputs" / "outputs.npz"
    if not outputs.is_file():
        return {"pass": False, "mode": spec.get("mode"), "per_output": {}, "reference_path": str(ref),
                "errors": ["the run wrote no outputs.npz (the last stage must use Sink)"]}
    return compare_files(outputs, ref, spec)


def oracle_error(report: dict) -> str:
    bad = [f"{k}: {r.get('reason') or 'max_abs_err=%.3g' % r.get('max_abs_err', float('nan'))}"
           for k, r in report["per_output"].items() if not r["passed"]]
    return "oracle failed: " + "; ".join([*report["errors"], *bad])


def build_result(*, status: str, error: Optional[str], cfg: dict, run_dir: Path,
                 stage_names: list[str], records: dict, publisher: Optional[dict],
                 first_frame_t: Optional[float], done_t: Optional[float], wall_s: float,
                 manifest: Optional[dict], placed: Optional[dict] = None,
                 latency_report: Optional[dict] = None) -> dict:
    published = int(publisher["frames"]) if publisher and "frames" in publisher else None
    first_rx = records.get(stage_names[0], {}).get("rx_items") if stage_names else None
    links = link_counts(stage_names, records)
    loss_free = None
    if published is not None and first_rx is not None and all(s in records for s in stage_names):
        loss_free = int(first_rx) == published and all(x["sent"] == x["received"] for x in links)
        if manifest is not None:
            loss_free = loss_free and bool(manifest.get("complete"))
    e2e = done_t - first_frame_t if first_frame_t is not None and done_t is not None else None
    return {
        "status": status,
        "error": error,
        "host": socket.gethostname(),
        "run_dir": str(run_dir),
        "stages": stage_names,
        "nodes": placed or {},
        "frames_published": published,
        "loss_free": loss_free,
        "links": links,
        "e2e_s": e2e,
        "wall_s": wall_s,
        "latency": latency_report,
        "publisher": publisher,
        "metrics": records,
        "outputs": manifest,
        "config": cfg,
    }


# --------------------------------------------------------------------------- #
# Processes
# --------------------------------------------------------------------------- #
class _Proc:
    def __init__(self, name: str, cmd: list[str], cwd: Path, env: dict, log: Path,
                 on_line: Optional[Callable[[str], None]] = None):
        self.name = name
        self.log = log
        self.p = self._start(cmd, cwd, env)
        self._t = threading.Thread(target=self._pump, args=(on_line,), daemon=True)
        self._t.start()

    def _start(self, cmd, cwd, env) -> subprocess.Popen:
        return subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)

    def interrupt(self) -> None:
        self.p.send_signal(signal.SIGINT)

    def _take(self, line: str) -> bool:
        """True if the line is for bench, not for the log."""
        return False

    def _pump(self, on_line):
        with open(self.log, "w", encoding="utf-8") as f:
            for line in self.p.stdout:  # type: ignore[union-attr]
                if self._take(line):
                    continue
                f.write(line)
                f.flush()
                if on_line:
                    on_line(line)

    def alive(self) -> bool:
        return self.p.poll() is None

    def stop(self, grace_s: float = 3.0):
        stop_all([self], grace_s)

    def tail(self, n: int = 30) -> str:
        try:
            return "\n".join(self.log.read_text(encoding="utf-8", errors="ignore").splitlines()[-n:])
        except OSError:
            return ""


class _NodeProc(_Proc):
    """A stage on another node, run by node_agent.py. Its metrics records arrive in ``records``."""

    def __init__(self, name, cmd, cwd, env, log, on_line=None, *, node: str, python: str = sys.executable):
        self.node, self.python = node, python
        self.records: list[dict] = []
        super().__init__(name, cmd, cwd, env, log, on_line)

    def _start(self, cmd, cwd, env) -> subprocess.Popen:
        p = subprocess.Popen(nodes.agent_command(self.node, "run", python=self.python), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        spec = {"cmd": cmd, "cwd": str(cwd), "env": nodes.portable_env(env), "metrics": env["DRAVA_METRICS_FILE"]}
        try:
            p.stdin.write(json.dumps(spec) + "\n")
            p.stdin.flush()
        except OSError:
            pass  # ssh already failed; its message is in the log
        return p

    def interrupt(self) -> None:
        # The agent stops the stage when stdin closes, also if bench itself dies.
        try:
            self.p.stdin.close()
        except OSError:
            pass

    def _take(self, line: str) -> bool:
        if not line.startswith(node_agent.METRICS_PREFIX):
            return False
        try:
            self.records.append(json.loads(line[len(node_agent.METRICS_PREFIX):]))
        except json.JSONDecodeError:
            pass
        return True

    def eos_record(self) -> Optional[dict]:
        found = [r for r in list(self.records) if is_eos_record(r, self.name)]
        return found[-1] if found else None


def stop_all(procs: list[_Proc], grace_s: float = 3.0) -> None:
    """SIGINT all at once, then kill whatever is still alive after grace_s."""
    live = [p for p in procs if p.alive()]
    for p in live:
        p.interrupt()
    end = time.monotonic() + grace_s
    for p in live:
        try:
            p.p.wait(timeout=max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.p.kill()
            p.p.wait(timeout=5)
    for p in procs:
        p._t.join(timeout=5)


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait(pred: Callable[[], bool], timeout_s: float, step: float = 0.1) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run_bench(opts: BenchOptions) -> dict:
    here = socket.gethostname()
    if looks_like_login(here):
        raise BenchError(f"{here} is a login node; run bench on a compute node "
                         f"(from elsewhere: --executor ssh:HOST --remote-node NODE)")
    app = Path(opts.app_dir).resolve()
    cfg_path = Path(opts.config).resolve() if opts.config else app / "pipeline.yaml"
    run_dir = Path(opts.run_dir).resolve() if opts.run_dir else \
        app / RUNS_DIRNAME / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ref = oracle_reference(app, opts.oracle) if opts.oracle else None
    run_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.monotonic()

    # xkrt sometimes aborts at stage init ("free(): invalid size"). Nothing was
    # measured yet, so retry like benchmark_two_stages.py; keep the crash files.
    crashes: list[str] = []
    while True:
        a = _attempt(opts, app, cfg_path, run_dir)
        if not a["startup_crash"] or len(crashes) >= opts.startup_retries:
            break
        crashes.append(a["error"].splitlines()[0])
        keep = run_dir / f"startup_crash_{len(crashes)}"
        keep.mkdir()
        for f in run_dir.iterdir():
            if not f.name.startswith("startup_crash_"):
                f.rename(keep / f.name)

    status, error, records, stage_names = a["status"], a["error"], a["records"], a["stage_names"]
    publisher_metrics = None
    pub_file = run_dir / "publisher.json"
    if pub_file.is_file():
        try:
            publisher_metrics = json.loads(pub_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    manifest_file = run_dir / "outputs" / "manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else None

    result = build_result(status=status, error=error, cfg=a["cfg"], run_dir=run_dir, stage_names=stage_names,
                          records=records, publisher=publisher_metrics, first_frame_t=a["marks"]["first_frame"],
                          done_t=a["marks"]["done"], wall_s=time.monotonic() - t_start, manifest=manifest,
                          placed=a["placed"], latency_report=a["latency"])
    result["startup_retries"] = len(crashes)
    if crashes:
        result["startup_crashes"] = crashes
    if status == "ok" and result["loss_free"] is False:
        first = stage_names[0]
        result["status"] = "fail"
        result["error"] = (f"frames lost: published={result['frames_published']} "
                           f"{first}_rx={records.get(first, {}).get('rx_items')} links={result['links']}"
                           + (f" outputs_complete={manifest.get('complete')}" if manifest else "")
                           + "".join(f"\n    {x}" for x in fetch_overflow(a["cfg"], records)))
    if ref is not None and status == "ok":
        result["oracle"] = grade(app, run_dir, ref)
        if result["status"] == "ok" and not result["oracle"]["pass"]:
            result["status"], result["error"] = "fail", oracle_error(result["oracle"])
    (run_dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


class _StartupCrash(BenchError):
    pass


def _clock_offsets(placed: dict[str, str], here: str, python: str) -> dict[str, tuple[float, float]]:
    return {n: nodes.clock_offset(n, python=python) for n in sorted(set(placed.values()) - {here})}


def measure_latency(trace_file: Path, stage_names: list[str], records: dict, placed: dict[str, str], here: str,
                    url: str, clocks: list[dict], python: str) -> Optional[dict]:
    """Latency split for a finished run; nats-server must still be up, for the link probe."""
    if not trace_file.is_file():
        return None
    offsets = {n: sum(c[n][0] for c in clocks) / len(clocks) for n in clocks[0]}
    sizes = {s: round(records[s]["rx_bytes"] / records[s]["rx_items"]) for s in stage_names
             if records.get(s, {}).get("rx_items") and "rx_bytes" in records[s]}
    links, error = None, None
    if len(sizes) == len(stage_names):
        try:
            one_way = {n: nodes.probe_link(None if n == here else n, url, sorted(set(sizes.values())), python=python)
                       for n in {here, *placed.values()}}
            # Every hop is sender -> server -> receiver.
            senders = [here, *(placed[s] for s in stage_names)]
            links = {s: one_way[a][sizes[s]] + one_way[placed[s]][sizes[s]] for a, s in zip(senders, stage_names)}
        except (nodes.NodeError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
    report = latency.split(latency.load_trace(trace_file), stage_names,
                           {s: offsets.get(placed[s], 0.0) for s in stage_names}, links)
    if report is None:
        return None
    for hop in report["hops"]:
        hop["message_bytes"] = sizes.get(hop["to"])
    report["clock"] = {n: {"offset_ms": off / 1e6, "error_ms": max(c[n][1] for c in clocks) / 1e6,
                           "drift_ms": (clocks[-1][n][0] - clocks[0][n][0]) / 1e6} for n, off in offsets.items()}
    if error:
        report["error"] = error
    return report


def _attempt(opts: BenchOptions, app: Path, cfg_path: Path, run_dir: Path) -> dict:
    """One try: nats, stages, publisher, wait for EOS, stop everything."""
    procs: list[_Proc] = []
    nats: Optional[_Proc] = None
    records: dict[str, dict] = {}
    marks: dict[str, Optional[float]] = {"first_frame": None, "done": None}
    cfg: dict = {}
    stage_names: list[str] = []
    status, error, crashed = "fail", None, False
    here = nodes.short(socket.gethostname())
    placed: dict[str, str] = {}
    latency_report: Optional[dict] = None

    try:
        report = validate_report(cfg_path)
        if not report["ok"]:
            raise BenchError("invalid config: " + "; ".join(e["message"] for e in report["errors"]))
        cfg = apply_sets(load_yaml(cfg_path), opts.sets)
        placed = nodes.placement(cfg, opts.nodes, here)
        for n in sorted(set(placed.values())):
            if looks_like_login(n):
                raise BenchError(f"{n} is a login node; drava must not run there")
        transport = cfg.get("transport") or {}
        if set(placed.values()) - {here} and transport.get("type") == "nats":
            transport["nats_url"] = nodes.reachable_url(str(transport.get("nats_url", "")), here)
        run_cfg = run_dir / "pipeline.yaml"
        run_cfg.write_text(dump_yaml(cfg) + "\n", encoding="utf-8")
        report = validate_report(run_cfg)
        if not report["ok"]:
            raise BenchError("invalid config after --set: " + "; ".join(e["message"] for e in report["errors"]))
        stage_names = report["stages"]

        if transport.get("type", "socket") != "nats":
            raise BenchError("bench supports the nats transport only for now")
        nats_url = transport.get("nats_url", "nats://127.0.0.1:4222")
        host, port = nats_host_port(nats_url)
        timeout_s = opts.timeout_s or float((cfg.get("benchmark") or {}).get("app_timeout_s") or 300)

        if opts.reuse_nats:
            if not _port_open(host, port):
                raise BenchError(f"--reuse-nats: nothing listening on {host}:{port}")
        else:
            if _port_open(host, port):
                raise BenchError(f"port {port} is in use (another nats-server?); stop it or pass --reuse-nats")
            tmpl = next((app / n for n in ("nats.conf", "config.nats") if (app / n).is_file()), app / "nats.conf")
            conf = run_dir / "nats.conf"
            conf.write_text(nats_config_text(tmpl.read_text(encoding="utf-8") if tmpl.is_file() else None,
                                             port, run_dir / "nats-store"), encoding="utf-8")
            nats = _Proc("nats", [opts.nats_command, "-c", str(conf)], run_dir, dict(os.environ),
                         run_dir / "nats.log")
            if not _wait(lambda: _port_open(host, port) or not nats.alive(), 20) or not nats.alive():
                raise BenchError(f"nats-server did not start:\n{nats.tail()}")

        clocks = [_clock_offsets(placed, here, opts.python)]

        graded_env = {k: str(v) for k, v in (oracle_spec(app).get("env") or {}).items()} if opts.oracle else {}
        base_env = {**DEFAULT_ENV, **os.environ, **graded_env, **opts.env}
        base_env["DRAVA_STAGE_CONFIG"] = str(run_cfg)
        base_env["DRAVA_OUTPUT_DIR"] = str(run_dir / "outputs")
        base_env["DRAVA_SINK_ARRAYS"] = "1" if opts.oracle else "0"

        ready: dict[str, threading.Event] = {s: threading.Event() for s in stage_names}
        for stage in reversed(stage_names):
            env = dict(base_env, DRAVA_STAGE_NAME=stage,
                       DRAVA_METRICS_FILE=str(run_dir / f"metrics_{stage}.jsonl"))
            cmd = opts.app_cmds.get(stage) or default_stage_cmd(stage, app, opts.python)
            ev = ready[stage]

            def on_stage(line, ev=ev):
                if "JetStream ready:" in line:
                    ev.set()

            log = run_dir / f"{stage}.log"
            if placed[stage] == here:
                procs.append(_Proc(stage, cmd, app, env, log, on_stage))
            else:
                procs.append(_NodeProc(stage, cmd, app, env, log, on_stage, node=placed[stage], python=opts.python))
        remote = {p.name: p for p in procs if isinstance(p, _NodeProc)}

        def all_ready():
            return all(e.is_set() for e in ready.values()) or any(not p.alive() for p in procs)

        _wait(all_ready, opts.ready_timeout_s, 0.2)
        for p in procs:
            if not p.alive():
                raise _StartupCrash(f"stage {p.name} exited during startup:\n{p.tail()}")
        if not all(e.is_set() for e in ready.values()):
            waiting = [s for s, e in ready.items() if not e.is_set()]
            raise BenchError(f"stages not ready after {opts.ready_timeout_s:.0f}s: {waiting}")

        def on_pub(line: str):
            if marks["first_frame"] is None and "first frame at" in line:
                marks["first_frame"] = time.monotonic()

        # Unbuffered: e2e_s starts when the "first frame at" line arrives, and a
        # buffered pipe would hold it until the publisher exits.
        pub_env = dict(base_env, PYTHONUNBUFFERED="1", DRAVA_PUBLISHER_METRICS_FILE=str(run_dir / "publisher.json"))
        pub = _Proc("publisher", opts.publisher or default_publisher_cmd(app, opts.python),
                    app, pub_env, run_dir / "publisher.log", on_pub)
        procs.append(pub)

        # Like benchmark_two_stages.py: the EOS wait starts when the publisher exits.
        pub_cfg = cfg.get("publisher") or {}
        rate = float(pub_cfg.get("rate_hz") or 0)
        pub_cap_s = 120 + (2 * float(pub_cfg.get("num_frames") or 0) / rate if rate > 0 else 0)
        pub_deadline = time.monotonic() + pub_cap_s
        eos_deadline = None
        terminal = stage_names[-1]
        while True:
            for s in stage_names:
                if s not in records:
                    rec = remote[s].eos_record() if s in remote else \
                        read_eos_record(run_dir / f"metrics_{s}.jsonl", s)
                    if rec is not None:
                        records[s] = rec
                        if s == terminal:
                            marks["done"] = time.monotonic()
            if len(records) == len(stage_names):
                break
            dead = [p for p in procs if p.name in stage_names and not p.alive() and p.name not in records]
            if dead:
                raise BenchError(f"stage {dead[0].name} exited before EOS:\n{dead[0].tail()}")
            now = time.monotonic()
            if pub.alive():
                if now > pub_deadline:
                    status = "timeout"
                    raise BenchError(f"publisher still running after {pub_cap_s:.0f}s")
            elif pub.p.returncode != 0:
                raise BenchError(f"publisher failed (rc={pub.p.returncode}):\n{pub.tail()}")
            elif eos_deadline is None:
                eos_deadline = now + timeout_s
            elif now > eos_deadline:
                status = "timeout"
                missing = [s for s in stage_names if s not in records]
                raise BenchError(f"no EOS from {missing} {timeout_s:.0f}s after the publisher finished")
            time.sleep(0.05)

        status = "ok"
        clocks.append(_clock_offsets(placed, here, opts.python))
        if terminal in remote:  # written on another node; give the shared home a moment
            _wait(lambda: (run_dir / "outputs" / "manifest.json").is_file(), 2)
        latency_report = measure_latency(run_dir / "outputs" / latency.TRACE_NAME, stage_names, records, placed,
                                         here, nats_url, clocks, opts.python)
    except _StartupCrash as exc:
        error, crashed = str(exc), True
    except (BenchError, nodes.NodeError) as exc:
        status = "fail" if status == "ok" else status
        error = str(exc)
    except Exception as exc:  # noqa: BLE001
        status = "fail"
        error = f"{type(exc).__name__}: {exc}"
    finally:
        stop_all(procs)
        if nats is not None:
            nats.stop()
    return {"status": status, "error": error, "cfg": cfg, "stage_names": stage_names,
            "records": records, "marks": marks, "startup_crash": crashed,
            "placed": placed, "latency": latency_report}


def summary(result: dict) -> str:
    head = f"{result['status'].upper()}: {result['run_dir']}"
    if result.get("error"):
        return f"{head}\n    {result['error']}"
    e2e = f"{result['e2e_s']:.3f}" if result.get("e2e_s") is not None else "n/a"
    lines = [head, f"    frames={result['frames_published']} loss_free={result['loss_free']} e2e_s={e2e}"]
    placed = result.get("nodes") or {}
    for s in result["stages"]:
        m = result["metrics"].get(s, {})
        lines.append(f"    {s}{' on ' + placed[s] if s in placed else ''}: rx={m.get('rx_items')} fps={m.get('stage_total_fps')} "
                     f"stage_s={m.get('stage_total_s')}")
    for x in result.get("links") or []:
        lines.append(f"    {x['from']} -> {x['to']}: sent={x['sent']} received={x['received']}")
    lat = result.get("latency")
    if lat:
        parts = " + ".join(f"{k} {lat[k + '_ms']['mean']:.1f}" for k in ("compute", "transport", "queuing")
                           if lat.get(k + "_ms"))
        lines.append(f"    latency: mean {lat['total_ms']['mean']:.1f} ms = {parts}; p95 {lat['total_ms']['p95']:.1f} ms")
    if result.get("outputs"):
        o = result["outputs"]
        lines.append(f"    outputs: {o['frames_received']}/{o['frames_expected']} frames, "
                     f"duplicates={o['duplicates']}")
    if result.get("oracle"):
        lines.append(f"    oracle: PASS against {result['oracle']['reference_path']}")
    return "\n".join(lines)
