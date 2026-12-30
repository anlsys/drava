"""Which checks an app has passed, in order: validate, lint, bench, oracle.

validate and lint are run now; bench and oracle come from the last run in the
ledger. A check that has results while an earlier one fails was skipped, and
gets a warning.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import ledger
from .lint import lint_app
from .schema import validate_report

CHECKS = ("validate", "lint", "bench", "oracle")
RECORDED = ("bench", "oracle")


def _oracle_pass(value) -> Optional[bool]:
    if isinstance(value, dict):
        value = value.get("pass")
    return value if isinstance(value, bool) else None


def status_report(app_dir, ledger_path=None, budget: Optional[int] = None) -> dict:
    app = Path(app_dir).resolve()
    checks: dict[str, dict] = {}

    v = validate_report(app / "pipeline.yaml")
    checks["validate"] = {"state": "pass" if v["ok"] else "fail",
                          "detail": "; ".join(e["message"] for e in v["errors"]) or None}

    li = lint_app(app)
    found = []
    for level in ("error", "warning"):
        rules = [i["rule"] for i in li["issues"] if (i["level"] == "error") == (level == "error")]
        if rules:
            found.append(f"{len(rules)} {level}s ({', '.join(sorted(set(rules)))})")
    checks["lint"] = {"state": "pass" if li["ok"] else "fail", "detail": "; ".join(found) or None}

    path = Path(ledger_path) if ledger_path else ledger.default_path(app)
    records = ledger.read(path)
    runs = [r for r in records if r.get("app") == str(app)]
    current = ledger.app_hash(app)
    last = runs[-1] if runs else None
    if last is None:
        checks["bench"] = {"state": "not run", "detail": None}
    else:
        ok = last.get("status") == "ok" and last.get("loss_free") is not False
        e2e = last.get("e2e_s")
        checks["bench"] = {
            "state": "pass" if ok else "fail",
            "detail": (f"e2e_s={e2e:.3f} loss_free={last.get('loss_free')}" if ok and e2e is not None
                       else last.get("error") or last.get("status")),
            "run_dir": last.get("run_dir"), "time": last.get("time"),
            "stale": last.get("app_hash") != current,
        }

    graded = [r for r in runs if _oracle_pass(r.get("oracle")) is not None]
    if not graded:
        checks["oracle"] = {"state": "not run", "detail": None}
    else:
        r = graded[-1]
        checks["oracle"] = {"state": "pass" if _oracle_pass(r["oracle"]) else "fail",
                            "detail": r.get("run_dir"), "time": r.get("time"),
                            "stale": r.get("app_hash") != current}

    warnings = []
    for i, name in enumerate(CHECKS):
        state = checks[name]["state"]
        if state == "pass":
            continue
        ran_later = [n for n in CHECKS[i + 1:] if n in RECORDED and checks[n]["state"] != "not run"]
        if ran_later:
            what = "failed" if state == "fail" else "was not run"
            warnings.append(f"{ran_later[0]} ran but {name} {what}; fix {name} first")
    for name in RECORDED:
        if checks[name].get("stale"):
            warnings.append(f"app changed since the last {name}; run it again")

    next_check = next((n for n in CHECKS if checks[n]["state"] != "pass" or checks[n].get("stale")), None)
    return {
        "app_dir": str(app),
        "ok": next_check is None,
        "checks": checks,
        "next": next_check,
        "warnings": warnings,
        "ledger": str(path),
        "runs": len(records),
        "app_runs": len(runs),
        "budget": budget,
    }


def format_status(rep: dict) -> str:
    lines = [f"{'OK' if rep['ok'] else 'NOT DONE'}: {rep['app_dir']}"]
    for name in CHECKS:
        c = rep["checks"][name]
        state = c["state"].upper() + (" (stale)" if c.get("stale") else "")
        lines.append(f"    {name:<9}{state:<16}{c.get('detail') or ''}")
    budget = f" of {rep['budget']}" if rep["budget"] is not None else ""
    lines.append(f"    runs: {rep['runs']}{budget} in {rep['ledger']}")
    for w in rep["warnings"]:
        lines.append(f"    warning: {w}")
    if rep["next"]:
        lines.append(f"    next: {rep['next']}")
    return "\n".join(lines)
