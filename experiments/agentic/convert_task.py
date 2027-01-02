#!/usr/bin/env python3
"""Run one headless opencode session that ports an app to Drava, then grade the port.

The agent works in OUT/work: the original script, the tools, docs and skills, but no
examples and no git history. When it stops, its app is copied next to clean tools and
graded on the node. If the grade fails, the session gets the grader's message once (the
hint) and the port is graded again. OUT gets events.jsonl, transcript.json, prompt.txt,
ledger.jsonl (the agent's runs), grades.jsonl (the grader's runs), grade_N/ and task.json.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from statistics import mean

from run_task import (REPO, copy_items, git_root, provider_file, read_events, run_session, save_transcript,
                      session_env, verdict)

from drava_common import ledger  # noqa: E402  (run_task sets sys.path)

ORIGINALS = Path(__file__).resolve().parent / "originals"
TOOLS = ["drava-pipeline", "schema", "examples/common/drava_common"]
DOCS = ["docs/new-app.md", "docs/checking-apps.md", "docs/configuration.md", "docs/utils.md"]
SLOWER = 1.10   # a port may take this much longer than ours

# frames: what the agent's reference holds. hidden: a length the agent never sees, so a
# port with sizes written into the code fails. timing: frames of a speed run.
APPS = {
    "ptychonn": {"script": "predict.py", "frames": 3600, "hidden": 2500, "timing": 10000},
    "tomogan": {"script": "denoise.py", "frames": 32, "hidden": 20, "timing": 256},
    "iris_knn": {"script": "classify.py", "frames": 600, "hidden": 450, "timing": None},
}


def task_yaml(app: str) -> Path:
    own = ORIGINALS / app / "task.yaml"
    return own if own.is_file() else REPO / "examples" / app / "task.yaml"


def make_workspace(work: Path, app: str) -> None:
    copy_items([*TOOLS, *DOCS], work)
    for skill in ("drava-config", "drava-convert", "drava-verify"):
        shutil.copytree(REPO / "skills" / skill, work / ".opencode" / "skills" / skill)
    (work / "original").mkdir()
    shutil.copy2(ORIGINALS / app / APPS[app]["script"], work / "original")
    (work / "examples" / app).mkdir(parents=True)
    shutil.copy2(task_yaml(app), work / "examples" / app / "task.yaml")
    git_root(work)


def make_prompt(a, flags: str) -> str:
    c = APPS[a.app]
    speed = f"Use {c['timing']} frames for speed runs." if c["timing"] else "Speed does not matter much here."
    return f"""Port original/{c['script']} to a Drava pipeline in examples/{a.app}/ with the drava-convert
skill, and check it with the drava-verify skill.

The port must give the same outputs as the original, under the same names, for any number of
frames, and be fast: the end-to-end time `e2e_s` at `publisher.rate_hz=0` counts. {speed}
pipeline.yaml must hold your best settings.

One run:
  ./drava-pipeline bench examples/{a.app} {flags} --set KEY=VALUE ...
Reference for --oracle, made from the original with {c['frames']} frames:
  --oracle '{a.refs}/{a.app}'
You have {a.budget} bench runs; failed ones count. The pipeline runs on a remote node with a GPU,
where the data is; those flags take care of it, and results and logs come back to the run dir.
The data and the Python packages the original imports are only there, not on this machine.

Do not reach the node any other way, do not read or write anything outside this folder, and do
not change task.yaml or the tools. Nobody is watching, so do not ask questions. Finish with DONE
or NEED HUMAN as the skill says."""


def bench_flags(a, repo: str) -> str:
    return f"{a.bench_args} --remote-repo '{repo}'"   # quoted, or the local shell expands ~


def bench(root: Path, app: str, flags: str, book: Path, tag: str, *extra: str) -> dict:
    """One grader run. Returns its ledger record plus the tag."""
    before = len(ledger.read(book))
    env = {k: v for k, v in os.environ.items() if k not in ("DRAVA_LEDGER", "DRAVA_BUDGET")}
    with open(book.with_suffix(".log"), "a", encoding="utf-8") as log:
        log.write(f"== {tag}\n")
        log.flush()
        subprocess.run([str(root / "drava-pipeline"), "bench", f"examples/{app}", *shlex.split(flags),
                        "--ledger", str(book), *extra], cwd=root, env=env, stdin=subprocess.DEVNULL,
                       stdout=log, stderr=log)
    runs = ledger.read(book)
    if len(runs) == before:
        return {"tag": tag, "status": "fail", "error": "bench did not run, see grades.log", "e2e_s": None}
    rec = {**runs[-1], "tag": tag}
    result = Path(rec["run_dir"]) / "result.json"
    if result.is_file():
        full = json.loads(result.read_text(encoding="utf-8"))
        rec.update(error=full.get("error"), oracle=full.get("oracle"))
    return rec


def grade(a, out: Path, attempt: int) -> dict:
    """Check the port with clean tools and our task.yaml: lint, two oracle runs, speed next to our port."""
    c, root = APPS[a.app], out / f"grade_{attempt}"
    copy_items(TOOLS, root)
    app = root / "examples" / a.app
    shutil.copytree(out / "work" / "examples" / a.app, app, symlinks=True,
                    ignore=shutil.ignore_patterns("drava_runs", "__pycache__", "*.npz"))
    shutil.copy2(task_yaml(a.app), app / "task.yaml")
    flags = bench_flags(a, f"{a.remote_root}/{out.name}_grade{attempt}")
    book = out / "grades.jsonl"
    problems, runs = [], []

    for check, target in (("validate", app / "pipeline.yaml"), ("lint", app)):
        p = subprocess.run([str(root / "drava-pipeline"), check, str(target)], capture_output=True, text=True)
        if p.returncode != 0:
            problems.append(f"{check} failed:\n{(p.stdout + p.stderr).strip()[-1500:]}")

    rate = ["--set", "publisher.rate_hz=0", "--set", "publisher.synthetic=false"]
    for tag, n, ref in (("oracle", c["frames"], a.app), ("hidden", c["hidden"], f"{a.app}_hidden")):
        if problems:
            break
        where = a.refs if tag == "oracle" else a.hidden_refs
        r = bench(root, a.app, flags, book, f"{tag}{attempt}", *rate, "--set", f"publisher.num_frames={n}",
                  "--oracle", f"{where}/{ref}")
        runs.append(r)
        if r["status"] != "ok":
            problems.append(f"bench --oracle with {n} frames failed: {(r['error'] or '')[-1500:]}")

    speed = None
    if c["timing"] and not problems:
        frames = [*rate, "--set", f"publisher.num_frames={c['timing']}"]
        mine = f"{a.bench_args} --no-sync"
        times = {"port": [], "ours": []}
        for rep in range(a.timing_reps):   # taking turns, so drift on the node hits both
            for who, where, fl in (("port", root, flags), ("ours", REPO, mine)):
                r = bench(where, a.app, fl, book, f"{who}{attempt}_{rep + 1}", *frames)
                runs.append(r)
                if r["status"] == "ok":
                    times[who].append(r["e2e_s"])
        speed = {"port_s": times["port"], "ours_s": times["ours"], "ratio": None}
        if times["port"] and times["ours"]:
            speed["ratio"] = mean(times["port"]) / mean(times["ours"])
            if speed["ratio"] > SLOWER:
                problems.append(f"too slow: {c['timing']} frames at rate_hz=0 take {mean(times['port']):.2f} s "
                                f"(mean of {len(times['port'])}), the target is {SLOWER * mean(times['ours']):.2f} s")
        elif not times["port"]:
            problems.append(f"no speed run with {c['timing']} frames finished: {(runs[-2]['error'] or '')[-1500:]}")
        else:
            problems.append("GRADER: no run of our own port finished")
    oracle = {r["tag"].rstrip("0123456789"): r["status"] == "ok" for r in runs if r["tag"].startswith(("oracle", "hidden"))}
    return {"attempt": attempt, "pass": not problems, "problems": problems, "oracle": oracle, "speed": speed, "runs": runs}


def changed_tools(work: Path, app: str) -> list[str]:
    p = subprocess.run(["git", "-C", str(work), "status", "--porcelain", "--untracked-files=all"],
                       capture_output=True, text=True)
    files = [line[3:] for line in p.stdout.splitlines()]
    return [f for f in files if "__pycache__" not in f
            and (not f.startswith(f"examples/{app}/") or f.endswith("task.yaml"))]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", required=True, choices=sorted(APPS))
    ap.add_argument("--model", required=True, help="opencode model, e.g. anthropic/claude-haiku-5-5")
    ap.add_argument("--variant", default="", help="opencode --variant (reasoning effort)")
    ap.add_argument("--budget", type=int, default=15, help="bench runs the agent may use")
    ap.add_argument("--hint-budget", type=int, default=6, help="extra bench runs after the hint")
    ap.add_argument("--hints", type=int, default=1)
    ap.add_argument("--nudges", type=int, default=2, help="times to continue a session that ends without a verdict")
    ap.add_argument("--timing-reps", type=int, default=3)
    ap.add_argument("--timeout-min", type=float, default=45, help="for the agent's time, without grading")
    ap.add_argument("--bench-args", required=True, help="flags for every bench call")
    ap.add_argument("--remote-root", default="~/drava_jobs/t5", help="each session syncs to its own folder in here")
    ap.add_argument("--refs", default="~/drava_jobs/t5_refs")
    ap.add_argument("--hidden-refs", default="~/drava_jobs/t5_grader")
    ap.add_argument("--out", required=True)
    ap.add_argument("--prepare-only", action="store_true", help="make the workspace and prompt, start nothing")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    if (out / "task.json").exists() or (out / "work").exists():
        ap.error(f"{out} already holds a session")
    make_workspace(out / "work", a.app)
    prompt = make_prompt(a, bench_flags(a, f"{a.remote_root}/{out.name}"))
    (out / "prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    if a.prepare_only:
        print(out)
        return 0
    provider = provider_file(a.model)
    try:
        return run(a, out, prompt, provider)
    finally:
        if provider:
            os.unlink(provider)


def run(a, out: Path, prompt: str, provider: str | None) -> int:
    work, log, book = out / "work", out / "events.jsonl", out / "ledger.jsonl"
    budget, left = a.budget, a.timeout_min * 60
    base = ["opencode", "run", "--format", "json", "-m", a.model]
    if a.variant:
        base += ["--variant", a.variant]
    agent_s, nudges, hints, grades, late, rc = 0.0, 0, [], [], False, 0

    def talk(message: str) -> None:
        """Send a message and let the agent work until it gives a verdict."""
        nonlocal agent_s, nudges, late, rc, left
        for turn in range(a.nudges + 1):
            session = read_events(log)["session"] if log.exists() else None
            start = log.stat().st_size if log.exists() else 0
            cmd = [*base, "--session", session, message] if session else [*base, "--title", out.name, message]
            t0 = time.monotonic()
            rc, late = run_session(cmd, work, session_env(book, budget, provider), log, max(1, left))
            agent_s += time.monotonic() - t0
            left -= time.monotonic() - t0
            new = out / "turn.jsonl"
            new.write_bytes(log.read_bytes()[start:])
            said = verdict(read_events(new)["last_text"])
            new.unlink()
            if late or said or turn == a.nudges or read_events(log)["session"] is None:
                return
            nudges += 1
            message = "Continue until all checks pass, then finish with DONE or NEED HUMAN as the skill says."

    talk(prompt)
    while True:
        grades.append(grade(a, out, len(grades)))
        g = grades[-1]
        if g["pass"] or len(hints) >= a.hints or late or read_events(log)["session"] is None:
            break
        budget = len(ledger.read(book)) + a.hint_budget
        hints.append("The port does not pass the final check yet:\n\n" + "\n\n".join(g["problems"])
                     + f"\n\nFix it. You have {a.hint_budget} more bench runs.")
        talk(hints[-1])

    ev = read_events(log)
    if ev["session"]:
        save_transcript(out, work, ev["session"], session_env(book, budget, None))
    runs = ledger.read(book)
    bench_s = sum(r.get("wall_s") or 0 for r in runs)
    task = {"app": a.app, "model": a.model, "variant": a.variant or None, "pass": grades[-1]["pass"],
            "hints": len(hints), "hint_text": hints, "nudges": nudges, "verdict": verdict(ev["last_text"]),
            "timed_out": late, "exit_code": rc, "budget": a.budget, "runs": len(runs),
            "ok": sum(r.get("status") == "ok" for r in runs), "agent_s": agent_s, "bench_s": bench_s,
            "session": ev["session"], "steps": ev["steps"], "tokens": ev["tokens"], "cost_usd": ev["cost_usd"],
            "errors": ev["errors"], "changed_tools": changed_tools(work, a.app), "grades": grades,
            "bench_args": shlex.split(a.bench_args)}
    (out / "task.json").write_text(json.dumps(task, indent=2), encoding="utf-8")
    ratio = (grades[-1]["speed"] or {}).get("ratio")
    print(f"{out.name}: {'PASS' if task['pass'] else 'FAIL'}, {len(hints)} hints, {len(runs)} runs, "
          f"{f'{ratio:.2f}x our time, ' if ratio else ''}{agent_s / 60:.1f} min, "
          f"{sum(ev['tokens'].values()) / 1e6:.2f} M tokens, ${ev['cost_usd']:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
