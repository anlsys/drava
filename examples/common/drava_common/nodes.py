"""Run stages on other nodes: placement, ssh commands, clock offsets, link probes.

bench, nats-server and the publisher run on one node. A stage with ``node:`` in
its config runs on that node, reached by plain ssh. The nodes must share the
home directory and have the same environment.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

AGENT = Path(__file__).resolve().parent / "node_agent.py"
_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
_LOOPBACK = ("127.0.0.1", "localhost", "0.0.0.0", "")
# Describe one machine or login, so they must not follow a stage to another node.
_HOST_ENV = {"HOSTNAME", "HOST", "PWD", "OLDPWD", "TMPDIR", "DISPLAY", "SHLVL", "_"}
_HOST_ENV_PREFIXES = ("SSH_", "XDG_", "COBALT_")
_LAUNCH_ENV = ("PATH", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME")


class NodeError(RuntimeError):
    pass


def short(host: str) -> str:
    return host.split(".")[0]


def placement(cfg: dict, nodes: list[str], here: Optional[str] = None) -> dict[str, str]:
    """{stage: node}. ``node:`` is a host name or an index into ``nodes``; no node means here."""
    here = short(here or socket.gethostname())
    out = {}
    for stage in cfg.get("stages") or []:
        name, node = str(stage.get("name")), stage.get("node")
        if node in (None, "", "local"):
            out[name] = here
        elif str(node).isdigit():
            if int(node) >= len(nodes):
                raise NodeError(f"stage {name}: node {node} needs at least {int(node) + 1} names in --nodes")
            out[name] = short(nodes[int(node)])
        else:
            out[name] = short(str(node))
    return out


def reachable_url(url: str, here: str) -> str:
    """A loopback NATS url is useless to other nodes; put this host's name in it."""
    hostport = url.replace("nats://", "").rsplit("/", 1)[0]
    host, _, port = hostport.partition(":")
    return f"nats://{here}:{port or 4222}" if host in _LOOPBACK else url


def portable_env(env: dict) -> dict:
    return {k: v for k, v in env.items() if k not in _HOST_ENV and not k.startswith(_HOST_ENV_PREFIXES)}


def agent_command(node: Optional[str], *args: str, python: str = sys.executable) -> list[str]:
    """argv for node_agent.py on ``node``, or on this machine if None."""
    argv = [python, "-u", str(AGENT), *args]
    if node is None:
        return argv
    env = [f"{k}={os.environ[k]}" for k in _LAUNCH_ENV if os.environ.get(k)]
    return [*_SSH, node, " ".join(shlex.quote(a) for a in ["env", *env, *argv])]


def best_offset(samples: list[tuple[int, int, int]]) -> tuple[float, float]:
    """(offset, error) in ns from (sent, remote, received) samples; the quickest exchange wins."""
    t0, remote, t1 = min(samples, key=lambda s: s[2] - s[0])
    return remote - (t0 + t1) / 2, (t1 - t0) / 2


def clock_offset(node: str, rounds: int = 100, python: str = sys.executable) -> tuple[float, float]:
    """(node clock - our clock, largest possible error) in ns."""
    p = subprocess.Popen(agent_command(node, "clock", python=python), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    samples = []
    try:
        for _ in range(rounds):
            t0 = time.time_ns()
            p.stdin.write("t\n")
            p.stdin.flush()
            line = p.stdout.readline()
            t1 = time.time_ns()
            if not line.strip().isdigit():
                break
            samples.append((t0, int(line), t1))
    except OSError:
        pass
    try:
        _, err = p.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()
        _, err = p.communicate()
    if not samples:
        raise NodeError(f"cannot reach {node} from {short(socket.gethostname())}: {err.strip()[-400:]}")
    return best_offset(samples)


def probe_link(node: Optional[str], url: str, sizes: list[int], python: str = sys.executable) -> dict[int, float]:
    """{message size: one-way ns between the node and the NATS server}."""
    p = subprocess.run(agent_command(node, "probe", url, ",".join(map(str, sizes)), python=python),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    lines = p.stdout.strip().splitlines()
    if p.returncode != 0 or not lines:
        raise NodeError(f"link probe failed on {node or 'this node'}: {p.stderr.strip()[-400:]}")
    return {int(k): float(v) for k, v in json.loads(lines[-1]).items()}
