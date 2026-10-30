"""Run `drava-pipeline bench` on another machine over ssh.

Copies the app (and drava_common) into a drava checkout on the remote host,
runs bench there with the local executor, and copies the run dir back. The
host is any name your ssh config knows. The remote checkout must already be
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

from .bench import RUNS_DIRNAME

# Synced next to the app so the remote runs the same tooling.
_TOOLING = ["examples/common/", "schema/", "drava-pipeline"]
_SAFE = re.compile(r"^[A-Za-z0-9_./~$-]+$")


@dataclass
class RemoteOptions:
    host: str
    remote_repo: str = "~/drava"
    setup: str = ""        # sourced before running, e.g. modules + venv
    sync: bool = True


def repo_root(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "drava-pipeline").is_file() and (p / "examples" / "common").is_dir():
            return p
    raise FileNotFoundError(f"{start} is not inside a drava checkout")


def _rpath(path: str) -> str:
    # Leave ~ and $HOME unquoted so the remote shell expands them.
    return path if _SAFE.match(path) else shlex.quote(path)


def plan(opts: RemoteOptions, app_dir: Path, bench_args: list[str],
         stamp: Optional[str] = None) -> tuple[list[list[str]], Path, str]:
    """Commands to run, local run dir, remote run dir (relative to the repo)."""
    app = app_dir.resolve()
    root = repo_root(app)
    app_rel = app.relative_to(root).as_posix()
    stamp = stamp or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_rel = f"{app_rel}/{RUNS_DIRNAME}/{stamp}"
    repo = opts.remote_repo.rstrip("/")
    host = opts.host

    cmds: list[list[str]] = []
    if opts.sync:
        cmds.append(["ssh", host, f"mkdir -p {_rpath(repo)}/{shlex.quote(app_rel)}"])
        rsync = ["rsync", "-az", "--filter=:- .gitignore", f"--exclude={RUNS_DIRNAME}/"]
        cmds.append(rsync + [f"{app}/", f"{host}:{repo}/{app_rel}/"])
        for item in _TOOLING:
            cmds.append(rsync + [f"{root}/{item}", f"{host}:{repo}/{item}"])

    remote = " ".join([
        *( [f"source {_rpath(opts.setup)} &&"] if opts.setup else [] ),
        f"cd {_rpath(repo)} &&",
        "./drava-pipeline bench", shlex.quote(app_rel),
        "--executor local --run-dir", shlex.quote(run_rel),
        *(shlex.quote(a) for a in bench_args),
    ])
    cmds.append(["ssh", host, f"bash -lc {shlex.quote(remote)}"])

    local_run = app / RUNS_DIRNAME / stamp
    cmds.append(["rsync", "-az", "--exclude=nats-store/", f"{host}:{repo}/{run_rel}/", f"{local_run}/"])
    return cmds, local_run, run_rel


def run_remote(opts: RemoteOptions, app_dir: Path, bench_args: list[str],
               stamp: Optional[str] = None) -> dict:
    cmds, local_run, _ = plan(opts, app_dir, bench_args, stamp)
    local_run.mkdir(parents=True, exist_ok=True)
    *before, fetch = cmds
    for cmd in before[:-1]:
        subprocess.run(cmd, check=True)
    run_rc = subprocess.run(before[-1]).returncode  # bench output streams through
    fetched = subprocess.run(fetch).returncode == 0
    result_file = local_run / "result.json"
    if fetched and result_file.is_file():
        return json.loads(result_file.read_text(encoding="utf-8"))
    return {"status": "fail", "run_dir": str(local_run), "stages": [], "metrics": {},
            "error": f"remote bench rc={run_rc}; no result.json fetched from {opts.host}"}
