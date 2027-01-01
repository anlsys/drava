"""Compare pipeline outputs with reference outputs from the original code.

Spec keys: ``mode`` (exact | allclose | psnr | accuracy), ``rtol``, ``atol``,
``threshold``, ``outputs`` (subset of names), ``permutation_invariant``, and
``per_output`` (``{name: {atol: ...}}``, overrides for one
output; whole-stream results go by their plain name).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import numpy as np

from .sink import load_outputs

MODES = ("exact", "allclose", "psnr", "accuracy")


def _sort_rows(a: np.ndarray) -> np.ndarray:
    if a.ndim == 0:
        return a
    flat = a.reshape(a.shape[0], -1)
    return a[np.lexsort(flat.T[::-1])]


def _compare_one(out: np.ndarray, ref: np.ndarray, spec: dict) -> dict:
    mode = spec.get("mode", "allclose")
    rec: dict[str, Any] = {"shape": list(out.shape), "ref_shape": list(ref.shape)}
    if out.shape != ref.shape:
        rec.update(passed=False, reason=f"shape {list(out.shape)} != reference {list(ref.shape)}")
        return rec
    if spec.get("permutation_invariant"):
        out, ref = _sort_rows(out), _sort_rows(ref)

    if mode == "exact":
        rec.update(passed=bool(np.array_equal(out, ref)), mismatches=int(np.count_nonzero(out != ref)))
        return rec
    if mode == "accuracy":
        acc = float(np.mean(out == ref)) if out.size else 1.0
        thr = float(spec.get("threshold", 1.0))
        rec.update(passed=acc >= thr, accuracy=acc, threshold=thr)
        return rec

    o, r = out.astype(np.float64), ref.astype(np.float64)
    diff = np.abs(o - r)
    rec["max_abs_err"] = float(diff.max()) if diff.size else 0.0
    rec["mean_abs_err"] = float(diff.mean()) if diff.size else 0.0
    if not np.all(np.isfinite(o)):
        rec.update(passed=False, reason="output contains NaN/Inf")
        return rec

    if mode == "allclose":
        rtol, atol = float(spec.get("rtol", 1e-5)), float(spec.get("atol", 1e-8))
        close = np.isclose(o, r, rtol=rtol, atol=atol)
        rec.update(passed=bool(close.all()), rtol=rtol, atol=atol,
                   mismatch_fraction=float(1.0 - close.mean()) if close.size else 0.0)
        return rec

    mse = float(np.mean((o - r) ** 2)) if o.size else 0.0
    data_range = float(r.max() - r.min()) if r.size else 0.0
    psnr = float("inf") if mse == 0 else 10.0 * np.log10((data_range or 1.0) ** 2 / mse)
    thr = float(spec.get("threshold", 40.0))
    rec.update(passed=psnr >= thr, psnr_db=psnr, threshold=thr)
    return rec


def compare(outputs: dict[str, np.ndarray], reference: dict[str, np.ndarray],
            spec: Optional[dict] = None) -> dict:
    spec = dict(spec or {})
    mode = spec.get("mode", "allclose")
    overrides = spec.pop("per_output", None) or {}
    names = list(spec.get("outputs") or reference.keys())
    report: dict[str, Any] = {"pass": False, "mode": mode, "per_output": {}, "errors": []}
    if mode not in MODES:
        report["errors"].append(f"unknown oracle mode '{mode}' (use one of {MODES})")
        return report
    unknown = sorted(set(overrides) - {n.removeprefix("result:") for n in names})
    if unknown:
        report["errors"].append(f"per_output names not in the reference: {unknown}")
    if not names:
        report["errors"].append("reference has no outputs to compare")
        return report
    for name in names:
        if name not in reference:
            report["errors"].append(f"'{name}' missing from reference")
        elif name not in outputs:
            report["errors"].append(f"'{name}' missing from pipeline outputs (have: {sorted(outputs)})")
        else:
            report["per_output"][name] = _compare_one(np.asarray(outputs[name]), np.asarray(reference[name]),
                                                       {**spec, **(overrides.get(name.removeprefix("result:")) or {})})
    report["pass"] = not report["errors"] and all(r["passed"] for r in report["per_output"].values())
    return report


def _flat(path: str | Path) -> dict[str, np.ndarray]:
    per_frame, results = load_outputs(path)
    return {**per_frame, **{f"result:{k}": v for k, v in results.items()}}


def compare_files(outputs_path: str | Path, reference_path: str | Path, spec: Optional[dict] = None) -> dict:
    """Compare two outputs.npz files (or dirs holding them)."""
    report = compare(_flat(outputs_path), _flat(reference_path), spec)
    report.update(outputs_path=str(outputs_path), reference_path=str(reference_path))
    return report
