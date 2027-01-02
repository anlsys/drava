#!/usr/bin/env python3
"""Plot best-so-far per tuning policy and write the comparison table.

DIR holds one folder per search, named POLICY_sSEED, each with the run ledger and
either summary.json (tune) or task.json (run_task). The --reruns file, if present, holds
reruns of each search's best config. Writes convergence.pdf/.png, table.md, table.csv.
"""
import argparse
import csv
import json
import re
from pathlib import Path
from statistics import mean, stdev

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

POLICIES = {  # folder prefix: (label, color, line style)
    "random": ("Random", "#666666", (0, (1, 1.5))),
    "grid": ("Grid", "#666666", (0, (5, 2))),
    "ytopt": ("ytopt", "#257de0", "-"),
    "llm": ("LLM", "#f47230", "-"),
    "llm-ytopt": ("LLM + ytopt", "#00b894", "-"),
}

MODELS = {"": "", "haiku": " (Haiku 5.5)", "fable": " (Fable 5.2)"}


def read_jsonl(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []


def load(root: Path, budget: int, reruns: str):
    repeats = {}
    for r in read_jsonl(root / reruns):
        repeats.setdefault(r["search"], []).append(r["e2e_s"] if r["status"] == "ok" else None)
    searches = []
    for d in sorted(root.iterdir()):
        m = re.fullmatch(r"([a-z-]+?)(?:_(haiku|fable))?_s(\d+)", d.name)
        runs = read_jsonl(d / "ledger.jsonl")
        done = (d / "task.json").is_file() or (d / "summary.json").is_file()
        if not m or m[1] not in POLICIES or not runs or not done:
            continue
        best, trace = None, []
        for r in runs[:budget]:
            if r["status"] == "ok" and r["e2e_s"] is not None:
                best = r["e2e_s"] if best is None else min(best, r["e2e_s"])
            trace.append(best)
        task = json.loads((d / "task.json").read_text()) if (d / "task.json").is_file() else None
        info = task or json.loads((d / "summary.json").read_text())
        searches.append({
            "name": d.name, "policy": m[1], "model": m[2] or "", "seed": int(m[3]), "trace": trace,
            "runs": len(runs), "failed": sum(r["status"] != "ok" for r in runs), "best": best,
            "repeats": repeats.get(d.name, []),
            "wall_min": (info["wall_s"] if task else info["search_wall_s"]) / 60,
            "tokens": sum(task["tokens"].values()) if task else None,
            "output": task["tokens"]["output"] + task["tokens"]["reasoning"] if task else None,
            "cost": task["cost_usd"] if task else None})
    return searches


def plot(searches, budget, out: Path):
    plt.rcParams.update({"font.size": 9, "font.family": "sans-serif", "pdf.fonttype": 42})
    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    top = []
    for policy, (label, color, style) in POLICIES.items():
        traces = [s["trace"] for s in searches if s["policy"] == policy and not s["model"]]
        # Start where every seed has a good run.
        pts = [(i + 1, [t[i] for t in traces]) for i in range(budget)
               if traces and all(len(t) > i and t[i] is not None for t in traces)]
        if not pts:
            continue
        x = [p[0] for p in pts]
        ax.fill_between(x, [min(v) for _, v in pts], [max(v) for _, v in pts], color=color, alpha=0.12, lw=0,
                        step="post")
        ax.plot(x, [mean(v) for _, v in pts], color=color, ls=style, lw=2, drawstyle="steps-post",
                label=f"{label} (n={len(traces)})")
        top += [mean(v) for i, v in pts if i >= 4]
    ax.set(xlim=(1, budget), xlabel="Runs used", ylabel="Best end-to-end time so far (s)")
    low = min(s["best"] for s in searches if s["best"])
    ax.set_ylim(low - 0.05 * (max(top) - low), max(top) + 0.05 * (max(top) - low))
    ax.grid(axis="y", color="#e7e7e7", lw=0.6)
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False)
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(out / f"convergence.{ext}", dpi=300)


def spread(values, digits=2):
    v = [x for x in values if x is not None]
    if not v:
        return "-"
    return f"{mean(v):.{digits}f}" + (f" ± {stdev(v):.{digits}f}" if len(v) > 1 else "")


def table(searches, out: Path):
    with open(out / "table.csv", "w", newline="") as f:
        cols = ["name", "policy", "model", "seed", "runs", "failed", "best", "repeat_mean", "wall_min", "tokens",
                "output", "cost"]
        w = csv.DictWriter(f, cols, extrasaction="ignore")
        w.writeheader()
        for s in searches:
            ok = [x for x in s["repeats"] if x is not None]
            w.writerow({**s, "repeat_mean": mean(ok) if ok else None})
    rows = ["| Policy | Seeds | Best e2e (s) | Best, rerun (s) | Failed runs | Search time (min) | Tokens (M) "
            "| Output tokens (k) | Cost (USD) |", "|---|---|---|---|---|---|---|---|---|"]
    for policy, (label, *_) in POLICIES.items():
        for model in ("", "haiku", "fable"):
            g = [s for s in searches if s["policy"] == policy and s["model"] == model]
            if not g:
                continue
            again = [mean([x for x in s["repeats"] if x is not None]) for s in g if any(s["repeats"])]
            scale = [(s["tokens"] / 1e6, s["output"] / 1e3, s["cost"]) for s in g if s["tokens"] is not None]
            tok, outp, cost = zip(*scale) if scale else ((), (), ())
            rows.append(f"| {label}{MODELS[model]} | {len(g)} | {spread([s['best'] for s in g])} "
                        f"| {spread(again)} | {spread([s['failed'] for s in g], 1)} "
                        f"| {spread([s['wall_min'] for s in g], 1)} | {spread(tok)} | {spread(outp, 1)} "
                        f"| {spread(cost)} |")
    (out / "table.md").write_text("\n".join(rows) + "\n")
    print("\n".join(rows))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--budget", type=int, default=64)
    ap.add_argument("--out", type=Path, default=None, help="default: DIR")
    ap.add_argument("--reruns", default="repeats.jsonl", help="file in DIR with reruns of each search's best config")
    a = ap.parse_args()
    out = a.out or a.dir
    out.mkdir(parents=True, exist_ok=True)
    found = load(a.dir, a.budget, a.reruns)
    table(found, out)
    plot(found, a.budget, out)
