#!/usr/bin/env python3
"""Table and figure of the conversion runs.

DIR holds one folder per session, named APP_MODEL_TRIAL, each with the task.json of
convert_task.py. Writes sessions.csv, table.md, ports.pdf/.png and audit.md. The audit
lists tool calls that name something outside the session's folder, for reading by hand.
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

APPS = {"ptychonn": "PtychoNN", "tomogan": "TomoGAN", "iris_knn": "iris"}
MODELS = {"haiku": ("Haiku 5.5", "#257de0", "o"), "gpt52": ("GPT-5.2", "#f47230", "s")}
OUTSIDE = re.compile(r"\bssh\s|\bscp\b|\brsync\b|github|drava_agentic/drava/|\.\./\.\./\.\.|t5_grader|drava_refs|"
                     r"~/drava/|pip install|curl|wget")


def load(root: Path) -> list[dict]:
    out = []
    for f in sorted(root.glob("*/task.json")):
        m = re.fullmatch(r"(.+)_(haiku|gpt52)_(.+)", f.parent.name)
        if not m:
            continue
        t = json.loads(f.read_text())
        last, first = t["grades"][-1], t["grades"][0]
        speed = last["speed"] or {}
        tok = t["tokens"]
        out.append({
            "name": f.parent.name, "app": m[1], "model": m[2], "trial": m[3], "pass": t["pass"],
            "pass_no_hint": first["pass"], "hints": t["hints"], "nudges": t["nudges"], "verdict": t["verdict"],
            "oracle": last["oracle"].get("oracle"), "hidden": last["oracle"].get("hidden"),
            "port_s": speed.get("port_s") or [], "ours_s": speed.get("ours_s") or [], "ratio": speed.get("ratio"),
            "runs": t["runs"], "agent_min": t["agent_s"] / 60, "steps": t["steps"],
            "tokens": sum(tok.values()), "output": tok["output"] + tok["reasoning"],
            "cost": t["cost_usd"] or None,   # opencode has no price for GPT-5.2 and says 0
            "changed_tools": t["changed_tools"]})
    return out


def spread(values, digits):
    v = [x for x in values if x is not None]
    return "-" if not v else f"{mean(v):.{digits}f}" + (f" ± {stdev(v):.{digits}f}" if len(v) > 1 else "")


def tables(sessions, out: Path):
    with open(out / "sessions.csv", "w", newline="") as f:
        w = csv.DictWriter(f, list(sessions[0]))
        w.writeheader()
        w.writerows({k: " ".join(f"{x:.3f}" if isinstance(x, float) else str(x) for x in v) if isinstance(v, list) else v
                     for k, v in s.items()} for s in sessions)
    rows = ["| App | Model | Trials | Pass, no hint | Pass, at most one hint | Time / ours | Bench runs | Agent time (min) "
            "| Tokens (M) | Output tokens (k) | Cost (USD) |", "|---" * 11 + "|"]
    for app, label in APPS.items():
        for model, (name, *_) in MODELS.items():
            g = [s for s in sessions if s["app"] == app and s["model"] == model]
            if g:
                rows.append(f"| {label} | {name} | {len(g)} | {sum(s['pass_no_hint'] for s in g)} "
                            f"| {sum(s['pass'] for s in g)} | {spread([s['ratio'] for s in g], 2)} "
                            f"| {spread([s['runs'] for s in g], 1)} | {spread([s['agent_min'] for s in g], 1)} "
                            f"| {spread([s['tokens'] / 1e6 for s in g], 2)} | {spread([s['output'] / 1e3 for s in g], 1)} "
                            f"| {spread([s['cost'] for s in g], 3)} |")
    (out / "table.md").write_text("\n".join(rows) + "\n")
    print("\n".join(rows))


def figure(sessions, out: Path):
    apps = [a for a in APPS if any(s["app"] == a and s["port_s"] for s in sessions)]
    if not apps:
        return
    plt.rcParams.update({"font.size": 9, "font.family": "sans-serif", "pdf.fonttype": 42})
    fig, axes = plt.subplots(1, len(apps), figsize=(3.3 * len(apps), 3.0), squeeze=False)
    for ax, app in zip(axes[0], apps):
        g = [s for s in sessions if s["app"] == app and s["port_s"]]
        ours = mean(x for s in g for x in s["ours_s"])
        ax.axhspan(0, 1.1 * ours, color="#f0f0f0", lw=0)
        ax.axhline(ours, color="#666666", lw=1.2, ls=(0, (5, 2)))
        x, ticks, gap = 0, [], 0
        for model, (name, color, marker) in MODELS.items():
            mine = [s for s in g if s["model"] == model]
            for s in mine:
                ax.plot([x] * len(s["port_s"]), s["port_s"], marker, color=color, ms=6, mec="white", mew=0.8,
                        label=name if s is mine[0] else None)
                ticks.append((x, s["trial"].lstrip("t")))
                x += 1
            gap = gap or x - 0.2
            x += 0.6
        ax.set_xticks([t[0] for t in ticks], [t[1] for t in ticks])
        ax.set_xlim(-0.6, x - 1)
        ax.set_ylim(0, 1.15 * max([1.1 * ours, *(v for s in g for v in s["port_s"])]))
        ax.annotate("our port", (gap, ours), xytext=(0, 2), textcoords="offset points", ha="center",
                    va="bottom", color="#666666", fontsize=8)
        ax.set_title(APPS[app], fontsize=9, loc="left")
        ax.set_xlabel("Trial")
        ax.set_axisbelow(True)
        ax.spines[["top", "right"]].set_visible(False)
    axes[0][0].set_ylabel("End-to-end time (s)")
    axes[0][0].legend(frameon=False, loc="lower left")
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(out / f"ports.{ext}", dpi=300)


def audit(root: Path, sessions, out: Path):
    lines = ["# Tool calls that name something outside the session folder", ""]
    for s in sessions:
        hits = []
        for line in (root / s["name"] / "events.jsonl").read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") == "tool_use":
                state = e["part"].get("state") or {}
                text = json.dumps(state.get("input"))
                text = text.replace(str((root / s["name"]).resolve()), "OUT")
                if OUTSIDE.search(text.replace("--executor ssh:jlse", "")):
                    hits.append(f"- {e['part'].get('tool')} ({state.get('status')}): `{text[:400]}`")
        lines += [f"## {s['name']}: {len(hits)} calls, changed tools: {s['changed_tools'] or 'none'}", *hits, ""]
    (out / "audit.md").write_text("\n".join(lines))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--out", type=Path, default=None, help="default: DIR")
    a = ap.parse_args()
    out = a.out or a.dir
    out.mkdir(parents=True, exist_ok=True)
    found = load(a.dir)
    if not found:
        raise SystemExit(f"no finished sessions in {a.dir}")
    tables(found, out)
    figure(found, out)
    audit(a.dir, found, out)
