"""Run `drava-pipeline bench` or `tune` on another machine over ssh.

Copies the app (and drava_common) into a drava checkout on the remote host,
runs the command there with the local executor, and copies the results back.
The host is any name your ssh config knows. With ``node`` set, the command
hops from the host (a login node) to that node, e.g. one held by a batch job;
the two must share the home directory. The remote checkout must already be
built; C++ changes are not synced or rebuilt.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .bench import RUNS_DIRNAME, BenchError, looks_like_login
from .tune import TUNE_DIRNAME

REFS_DIRNAME = "drava_refs"
# outputs.npz can be gigabytes and is graded where it was written, so it stays there.
_FETCH_EXCLUDES = ["--exclude=nats-store/", "--exclude=outputs.npz"]
# Synced next to the app so the remote runs the same tooling.
_TOOLING = ["examples/common/", "schema/", "drava-pipeline"]
_EXCLUDES = [f"--exclude={RUNS_DIRNAME}/", f"--exclude={TUNE_DIRNAME}/", f"--exclude={REFS_DIRNAME}/",
             "--exclude=__pycache__/", "--exclude=*.pyc", "--exclude=.DS_Store"]
_SAFE = re.compile(r"^[A-Za-z0-9_./~$-]+$")


@dataclass
class RemoteOptions:
    host: str
    node: str = ""         # run on this node, reached by ssh from host
    remote_repo: str = "~/drava"
    setup: str = ""        # sourced before running, e.g. modules + venv
    sync: bool = True

    @property
    def where(self) -> str:
        return f"{self.node} via {self.host}" if self.node else self.host


def repo_root(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "drava-pipeline").is_file() and (p / "examples" / "common").is_dir():
            return p
    raise FileNotFoundError(f"{start} is not inside a drava checkout")


def _rpath(path: str) -> str:
    # Leave ~ and $HOME unquoted so the remote shell expands them.
    return path if _SAFE.match(path) else shlex.quote(path)


def ssh_command(opts: RemoteOptions, command: str, login_shell: bool = True) -> list[str]:
    """argv that runs ``command`` on the node (or the host if no node is set)."""
    cmd = f"bash -lc {shlex.quote(command)}" if login_shell else command
    if opts.node:
        cmd = f"ssh -o BatchMode=yes {shlex.quote(opts.node)} {shlex.quote(cmd)}"
    return ["ssh", opts.host, cmd]


def preflight(opts: RemoteOptions) -> str:
    """Hostname the runs would execute on. Refuses login nodes."""
    try:
        p = subprocess.run(ssh_command(opts, "hostname", login_shell=False),
                           capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise BenchError(f"ssh to {opts.where} timed out") from None
    lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
    if p.returncode != 0 or not lines:
        raise BenchError(f"cannot reach {opts.where}: {p.stderr.strip()[-400:]}")
    host = lines[-1]
    if looks_like_login(host):
        hint = "pick a compute node" if opts.node else "hold a compute node and pass --remote-node NODE"
        raise BenchError(f"{host} is a login node; drava must not run there ({hint})")
    return host


def _sync(opts: RemoteOptions, root: Path, app: Path, app_rel: str, extra_dirs=()) -> list[list[str]]:
    repo = opts.remote_repo.rstrip("/")
    dirs = [app_rel, *extra_dirs] if opts.sync else list(extra_dirs)
    cmds = [["ssh", opts.host, "mkdir -p " + " ".join(f"{_rpath(repo)}/{shlex.quote(d)}" for d in dirs)]] \
        if dirs else []
    if opts.sync:
        rsync = ["rsync", "-az", *_EXCLUDES]
        cmds.append(rsync + [f"{app}/", f"{opts.host}:{repo}/{app_rel}/"])
        for item in _TOOLING:
            cmds.append(rsync + [f"{root}/{item}", f"{opts.host}:{repo}/{item}"])
    return cmds


def _remote_cli(opts: RemoteOptions, args: list[str]) -> str:
    return " ".join([
        *([f"source {_rpath(opts.setup)} &&"] if opts.setup else []),
        f"cd {_rpath(opts.remote_repo.rstrip('/'))} &&",
        "./drava-pipeline", *(shlex.quote(a) for a in args),
    ])


def plan(opts: RemoteOptions, app_dir: Path, bench_args: list[str],
         stamp: Optional[str] = None) -> tuple[list[list[str]], Path, str]:
    """Commands to run, local run dir, remote run dir (relative to the repo)."""
    app = app_dir.resolve()
    root = repo_root(app)
    app_rel = app.relative_to(root).as_posix()
    stamp = stamp or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_rel = f"{app_rel}/{RUNS_DIRNAME}/{stamp}"
    repo = opts.remote_repo.rstrip("/")

    cmds = _sync(opts, root, app, app_rel)
    cmds.append(ssh_command(opts, _remote_cli(
        opts, ["bench", app_rel, "--executor", "local", "--run-dir", run_rel, *bench_args])))
    local_run = app / RUNS_DIRNAME / stamp
    cmds.append(["rsync", "-az", *_FETCH_EXCLUDES, f"{opts.host}:{repo}/{run_rel}/", f"{local_run}/"])
    return cmds, local_run, run_rel


def _run_steps(steps: list[list[str]]) -> None:
    for cmd in steps:
        if subprocess.run(cmd).returncode != 0:
            raise BenchError(f"remote setup failed: {' '.join(cmd)}")


def run_remote(opts: RemoteOptions, app_dir: Path, bench_args: list[str],
               stamp: Optional[str] = None) -> dict:
    cmds, local_run, _ = plan(opts, app_dir, bench_args, stamp)
    *before, run, fetch = cmds
    _run_steps(before)
    local_run.mkdir(parents=True, exist_ok=True)
    run_rc = subprocess.run(run).returncode  # bench output streams through
    fetched = subprocess.run(fetch).returncode == 0
    result_file = local_run / "result.json"
    if fetched and result_file.is_file():
        result = json.loads(result_file.read_text(encoding="utf-8"))
        result["remote_run_dir"] = result.get("run_dir")
        result["run_dir"] = str(local_run)
        return result
    return {"status": "fail", "run_dir": str(local_run), "stages": [], "metrics": {},
            "error": f"remote bench rc={run_rc}; no result.json fetched from {opts.where}"}


def plan_tune(opts: RemoteOptions, app_dir: Path, space_file: Path, tune_args: list[str],
              name: str) -> tuple[list[list[str]], Path, str]:
    """Commands to run the whole search remotely, local out dir, remote out dir."""
    app = app_dir.resolve()
    root = repo_root(app)
    app_rel = app.relative_to(root).as_posix()
    out_rel = f"{app_rel}/{TUNE_DIRNAME}/{name}"
    repo = opts.remote_repo.rstrip("/")

    cmds = _sync(opts, root, app, app_rel, extra_dirs=[out_rel])
    cmds.append(["rsync", "-az", str(Path(space_file).resolve()), f"{opts.host}:{repo}/{out_rel}/space.yaml"])
    cmds.append(ssh_command(opts, _remote_cli(opts, [
        "tune", app_rel, "--executor", "local", "--space", f"{out_rel}/space.yaml",
        "--out-dir", out_rel, "--ledger", f"{out_rel}/ledger.jsonl", *tune_args])))
    local_out = app / TUNE_DIRNAME / name
    cmds.append(["rsync", "-az", *_FETCH_EXCLUDES, f"{opts.host}:{repo}/{out_rel}/", f"{local_out}/"])
    return cmds, local_out, out_rel


def run_remote_tune(opts: RemoteOptions, app_dir: Path, space_file: Path, tune_args: list[str],
                    name: str) -> tuple[int, Path]:
    """Run the search remotely and fetch its out dir. Returns (remote rc, local out dir)."""
    cmds, local_out, _ = plan_tune(opts, app_dir, space_file, tune_args, name)
    *before, run, fetch = cmds
    _run_steps(before)
    local_out.mkdir(parents=True, exist_ok=True)
    rc = subprocess.run(run).returncode
    if subprocess.run(fetch).returncode != 0:
        raise BenchError(f"could not fetch {name} from {opts.where} (remote rc={rc})")
    return rc, local_out
