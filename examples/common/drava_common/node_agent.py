"""Helper that bench starts over ssh on each remote node. Stdlib only.

    node_agent.py run     run one stage; stdin carries its spec, and closing stdin stops it
    node_agent.py clock   answer each line with this node's wall clock in ns
    node_agent.py probe   time NATS round trips from this node, one result per message size

Metrics records are sent back on stdout as they are written: a file on a shared
home can take seconds to show up on another node, which would distort e2e_s.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

METRICS_PREFIX = "@@drava-metrics "
STOP_GRACE_S = 2.0


def run() -> int:
    spec = json.loads(sys.stdin.readline())
    lock = threading.Lock()
    done = threading.Event()

    def emit(line: str) -> None:
        with lock:
            try:
                sys.stdout.write(line if line.endswith("\n") else line + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, ValueError):
                pass

    child = subprocess.Popen(spec["cmd"], cwd=spec["cwd"], env={**os.environ, **spec["env"]},
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace", bufsize=1, start_new_session=True)

    def stop_on_eof():
        for _ in sys.stdin:
            pass
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)

    def tail_metrics():
        pos, last = 0, False
        while True:
            try:
                with open(spec["metrics"], "rb") as f:
                    f.seek(pos)
                    data = f.read()
            except OSError:
                data = b""
            end = data.rfind(b"\n") + 1
            for raw in data[:end].splitlines():
                emit(METRICS_PREFIX + raw.decode("utf-8", "replace"))
            pos += end
            if last:
                return
            last = done.wait(0.02)

    threading.Thread(target=stop_on_eof, daemon=True).start()
    tail = threading.Thread(target=tail_metrics, daemon=True)
    tail.start()
    for line in child.stdout:
        emit(line)
    rc = child.wait()
    done.set()
    tail.join(timeout=5)
    return rc if rc >= 0 else 128 - rc


def clock() -> int:
    for _ in sys.stdin:
        print(time.time_ns(), flush=True)
    return 0


def probe(url: str, sizes: list[int], count: int = 30, warmup: int = 5) -> int:
    """Median one-way time node -> server (half a round trip), in ns, per message size."""
    import asyncio
    import statistics
    import uuid

    async def main():
        from nats.aio.client import Client as NATS

        nc = NATS()
        await nc.connect(url)
        subject = f"drava.probe.{uuid.uuid4().hex}"
        sub = await nc.subscribe(subject)
        out = {}
        for size in sizes:
            payload, rtts = bytes(size), []
            for i in range(warmup + count):
                t = time.perf_counter_ns()
                await nc.publish(subject, payload)
                await sub.next_msg(timeout=10)
                if i >= warmup:
                    rtts.append(time.perf_counter_ns() - t)
            out[str(size)] = statistics.median(rtts) / 2
        await nc.close()
        return out

    print(json.dumps(asyncio.run(main())), flush=True)
    return 0


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "run":
        sys.exit(run())
    if mode == "clock":
        sys.exit(clock())
    sys.exit(probe(sys.argv[2], [int(s) for s in sys.argv[3].split(",")]))
