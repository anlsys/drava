#!/usr/bin/env python3
"""Run one headless opencode session that tunes a pipeline, and save what it did.

The agent works in OUT/work, a copy of the app and the tools without earlier tuning
results. OUT gets events.jsonl (raw event stream), transcript.json, prompt.txt,
ledger.jsonl (every run) and task.json (tokens, cost, wall time, best run).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "examples" / "common"))

from drava_common import ledger  # noqa: E402

MODES = ("llm", "llm-ytopt")
COPY = ["drava-pipeline", "schema", "examples/common/drava_common", "docs/utils.md", "docs/checking-apps.md"]
IGNORE = shutil.ignore_patterns("drava_runs", "drava_tune", "drava_refs", "bench_logs*", "tune_logs*", "__pycache__",
                                "aggregate*.csv", "tune_*.py", "archive", "pvapy_baseline", "JLSE.md", "*.npz", "*.npy", "*.h5", ".DS_Store")
# No asking in a headless session: what is not allowed is refused.
PERMISSION = {"*": "allow", "external_directory": "deny", "webfetch": "deny", "websearch": "deny",
              "task": "deny", "question": "deny", "doom_loop": "allow"}


def copy_items(items: list[str], dest: Path) -> None:
    for item in items:
        src, dst = REPO / item, dest / item
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=IGNORE)
        else:
            shutil.copy2(src, dst)


def make_workspace(work: Path, app: str, space: Path) -> None:
    copy_items([*COPY, app], work)
    shutil.copytree(REPO / "skills", work / ".opencode" / "skills")
    shutil.copy2(space, work / "space.yaml")
    git_root(work)


def git_root(work: Path) -> None:
    """Its own git root, so opencode does not pick up files from the folders above."""
    git = ["git", "-C", str(work), "-c", "user.name=run_task", "-c", "user.email=run_task@localhost"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "start"], check=True)


def make_prompt(a) -> str:
    return f"""Tune the Drava pipeline in {a.app} with the drava-tune skill, mode `{a.mode}`.

Goal: the lowest end-to-end time `e2e_s` over the space in space.yaml.
Budget: {a.budget} runs in total. Random seed for ytopt: {a.seed}.

One run:
  ./drava-pipeline bench {a.app} {a.bench_args} --set KEY=VALUE ... --env NAME=VALUE ...
A ytopt search (mode llm-ytopt only):
  ./drava-pipeline tune {a.app} {a.bench_args} --policy ytopt --seed {a.seed} --space FILE --budget N

The pipeline runs on a remote node; those flags take care of it. Do not reach the node
any other way, and do not read or write anything outside this folder. Nobody is
watching, so do not ask questions. Finish with DONE or NEED HUMAN as the skill says."""


def provider_file(model: str) -> str | None:
    """Config file with the model's provider, if the folder above this repo defines it.

    opencode only reads that config from inside the folder, not from the clean copies.
    It holds an API key, so it goes to a private temp file and not into OUT or the
    environment. The caller deletes it.
    """
    top = REPO.parent
    p = subprocess.run(["opencode", "debug", "config"], cwd=top, env={**os.environ, "PWD": str(top)},
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    name = model.split("/", 1)[0]
    block = (json.loads(p.stdout).get("provider") or {}).get(name) if p.returncode == 0 else None
    if not block:
        return None
    fd, path = tempfile.mkstemp(prefix="run_task_", suffix=".json", dir="/tmp")  # mode 0600
    with os.fdopen(fd, "w") as f:
        json.dump({"provider": {name: block}}, f)
    return path


def session_env(book: Path, budget: int, provider: str | None) -> dict:
    env = dict(os.environ, DRAVA_LEDGER=str(book), DRAVA_BUDGET=str(budget), DRAVA_REMOTE_ONLY="1",
               OPENCODE_CONFIG_CONTENT=json.dumps({"permission": PERMISSION, "share": "disabled"}),
               OPENCODE_DISABLE_CLAUDE_CODE="1", OPENCODE_DISABLE_AUTOUPDATE="1",
               OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS=str(60 * 60 * 1000))
    if provider:
        env["OPENCODE_CONFIG"] = provider
    return env


def save_transcript(out: Path, work: Path, session: str, env: dict) -> None:
    with open(out / "transcript.json", "w", encoding="utf-8") as f:
        subprocess.run(["opencode", "export", session], cwd=work, stdin=subprocess.DEVNULL, stdout=f,
                       stderr=subprocess.DEVNULL, env={**env, "PWD": str(work)})


def run_session(cmd: list[str], cwd: Path, env: dict, log: Path, timeout_s: float) -> tuple[int, bool]:
    """Append opencode's events to log. Returns (exit code, timed out)."""
    with open(log, "a", encoding="utf-8") as f:
        # opencode takes its folder from PWD, not from the real working directory.
        p = subprocess.Popen(cmd, cwd=cwd, env={**env, "PWD": str(cwd)}, stdin=subprocess.DEVNULL, stdout=f, stderr=f,
                             start_new_session=True)
        late = threading.Event()

        def stop():
            late.set()
            os.killpg(p.pid, 15)

        timer = threading.Timer(timeout_s, stop)
        timer.start()
        try:
            return p.wait(), late.is_set()
        finally:
            timer.cancel()


def read_events(log: Path) -> dict:
    out = {"session": None, "steps": 0, "cost_usd": 0.0, "last_text": "", "errors": [],
           "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}}
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        out["session"] = out["session"] or e.get("sessionID")
        part = e.get("part") or {}
        if e.get("type") == "step_finish":
            t = part.get("tokens") or {}
            out["steps"] += 1
            out["cost_usd"] += part.get("cost") or 0.0
            for k in ("input", "output", "reasoning"):
                out["tokens"][k] += t.get(k) or 0
            for k in ("read", "write"):
                out["tokens"][f"cache_{k}"] += (t.get("cache") or {}).get(k) or 0
        elif e.get("type") == "text":
            out["last_text"] = part.get("text") or out["last_text"]
        elif e.get("type") == "error":
            out["errors"].append(e.get("error"))
    return out


def verdict(text: str) -> str | None:
    lines = [ln.strip(" *`") for ln in text.splitlines() if ln.strip()]
    if lines and lines[-1].startswith("NEED HUMAN"):
        return "NEED HUMAN"
    return "DONE" if lines and lines[-1].startswith("DONE") else None


def best_run(runs: list[dict]) -> dict | None:
    ok = [r for r in runs if r.get("status") == "ok" and r.get("e2e_s") is not None]
    return min(ok, key=lambda r: r["e2e_s"]) if ok else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, help="opencode model, e.g. anthropic/claude-opus-5-5")
    ap.add_argument("--variant", default="", help="opencode --variant (reasoning effort)")
    ap.add_argument("--mode", required=True, choices=MODES)
    ap.add_argument("--app", default="examples/ptychonn")
    ap.add_argument("--space", default=str(REPO / "examples/ptychonn/tune_space_nodes.yaml"))
    ap.add_argument("--budget", type=int, default=64)
    ap.add_argument("--seed", type=int, default=1, help="passed to ytopt; the model itself has no seed")
    ap.add_argument("--bench-args", required=True, help="flags for every bench and tune call")
    ap.add_argument("--out", required=True)
    ap.add_argument("--timeout-min", type=float, default=90)
    ap.add_argument("--nudges", type=int, default=3, help="times to continue a session that stops early")
    ap.add_argument("--prepare-only", action="store_true", help="make the workspace and prompt, start nothing")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    if (out / "task.json").exists() or (out / "work").exists():
        ap.error(f"{out} already holds a session")
    work, log, book = out / "work", out / "events.jsonl", out / "ledger.jsonl"
    make_workspace(work, a.app, Path(a.space))
    prompt = make_prompt(a)
    (out / "prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    if a.prepare_only:
        print(out)
        return 0

    provider = provider_file(a.model)
    env = session_env(book, a.budget, provider)
    try:
        return tune_session(a, out, work, log, book, prompt, env)
    finally:
        if provider:
            os.unlink(provider)


def tune_session(a, out: Path, work: Path, log: Path, book: Path, prompt: str, env: dict) -> int:
    base = ["opencode", "run", "--format", "json", "-m", a.model]
    if a.variant:
        base += ["--variant", a.variant]

    t0 = time.monotonic()
    end = t0 + a.timeout_min * 60
    rc, late = run_session([*base, "--title", out.name, prompt], work, env, log, a.timeout_min * 60)
    nudges = 0
    while not late and nudges < a.nudges:
        ev, used = read_events(log), len(ledger.read(book))
        if used >= a.budget or ev["session"] is None or verdict(ev["last_text"]) == "NEED HUMAN":
            break
        nudges += 1
        msg = f"{a.budget - used} of {a.budget} runs are left. Continue the search until the budget is used up."
        rc, late = run_session([*base, "--session", ev["session"], msg], work, env, log, max(1, end - time.monotonic()))
    wall = time.monotonic() - t0

    ev = read_events(log)
    if ev["session"]:
        save_transcript(out, work, ev["session"], env)
    runs = ledger.read(book)
    bench_s = sum(r.get("wall_s") or 0 for r in runs)
    task = {"model": a.model, "variant": a.variant or None, "mode": a.mode, "seed": a.seed, "budget": a.budget,
            "runs": len(runs), "ok": sum(r.get("status") == "ok" for r in runs), "verdict": verdict(ev["last_text"]),
            "exit_code": rc, "timed_out": late, "nudges": nudges, "wall_s": wall, "bench_s": bench_s,
            "other_s": wall - bench_s, "session": ev["session"], "steps": ev["steps"], "tokens": ev["tokens"],
            "cost_usd": ev["cost_usd"], "errors": ev["errors"], "best": best_run(runs),
            "bench_args": shlex.split(a.bench_args)}
    (out / "task.json").write_text(json.dumps(task, indent=2), encoding="utf-8")
    b = task["best"]
    print(f"{out.name}: {len(runs)}/{a.budget} runs, best {b['e2e_s']:.3f} s, " if b else f"{out.name}: no good run, ",
          f"{wall / 60:.1f} min, ${ev['cost_usd']:.2f}, {task['verdict']}", sep="")
    return 0 if len(runs) >= a.budget else 1


if __name__ == "__main__":
    sys.exit(main())
