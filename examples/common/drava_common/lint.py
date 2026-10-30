"""Lint a Drava app dir for bugs we have hit before. Rules: docs/checking-apps.md."""

from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

_KNOB_SETTERS = {
    "set_callback_batch", "set_callback_flush_timeout_ms", "set_callback_serialize",
    "set_forward_eos",
}
_SKIP_DIRS = {"archive", "tests", "__pycache__", ".scratch"}
_SUPPRESS_RE = re.compile(r"#\s*drava-lint:\s*ignore\b\s*([A-Z0-9,\s]*)")
_POS_NAMES = re.compile(r"^(start|end|begin|stop|offset|off|pos|position|idx|index|first|last)(_\w+)?$")

_HINT_EOS = "EOS is runtime-owned; use drava.run(func, on_end_of_stream=...)"
_HINT_INDEX = "base_index is not an absolute position; carry the frame index in the payload"
_HINT_REPLAY = "redelivery replays frames; assign by frame index or keep a seen-mask (drava_common.sink.Sink)"


@dataclass
class LintIssue:
    rule: str
    level: str
    file: str
    line: int
    message: str
    hint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        s = f"{self.file}:{self.line}: {self.rule} {self.level}: {self.message}"
        return f"{s} (hint: {self.hint})" if self.hint else s


def _suppressed(lines: list[str], lineno: int, rule: str) -> bool:
    if not (1 <= lineno <= len(lines)):
        return False
    m = _SUPPRESS_RE.search(lines[lineno - 1])
    if not m:
        return False
    ids = [x.strip() for x in m.group(1).split(",") if x.strip()]
    return not ids or rule in ids


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _root_name(node: ast.AST) -> Optional[str]:
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _uses_base_index(node) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "base_index" for n in ast.walk(node))


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel: str, lines: list[str]):
        self.rel = rel
        self.lines = lines
        self.issues: list[LintIssue] = []
        self.module_names: set[str] = set()
        self.func_depth = 0
        self.guarded = False

    def add(self, rule, level, node, msg, hint=""):
        line = getattr(node, "lineno", 0)
        if not _suppressed(self.lines, line, rule):
            self.issues.append(LintIssue(rule, level, self.rel, line, msg, hint))

    def collect_module_names(self, tree: ast.Module):
        for node in tree.body:
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for t in targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        self.module_names.add(n.id)

    def visit_FunctionDef(self, node):
        # A function that consults a seen-mask is already redelivery-aware (D003).
        guarded = any(
            (isinstance(n, ast.Name) and "seen" in n.id.lower())
            or (isinstance(n, ast.Attribute) and "seen" in n.attr.lower())
            for n in ast.walk(node)
        )
        prev, self.guarded = self.guarded, guarded
        self.func_depth += 1
        self.generic_visit(node)
        self.func_depth -= 1
        self.guarded = prev

    visit_AsyncFunctionDef = visit_FunctionDef

    # D001 / D007
    def visit_Constant(self, node):
        v = node.value
        if isinstance(v, (str, bytes)):
            text = v if isinstance(v, str) else v.decode("latin-1")
            if "DRAVA_EOS" in text:
                self.add("D001", "error", node, "stage code references the DRAVA_EOS marker", _HINT_EOS)
            if "drava-metrics" in text:
                self.add("D007", "warning", node, "parses '[drava-metrics]' log lines",
                         "read the JSONL metrics file (DRAVA_METRICS_FILE / metrics.output_path)")

    # D002
    def visit_Subscript(self, node):
        if _uses_base_index(node.slice):
            self.add("D002", "error", node, "base_index used as an array position", _HINT_INDEX)
        self.generic_visit(node)

    def visit_keyword(self, node):
        if node.arg and _POS_NAMES.match(node.arg) and _uses_base_index(node.value):
            self.add("D002", "error", node.value, f"base_index passed as position '{node.arg}='", _HINT_INDEX)
        self.generic_visit(node)

    def visit_Assign(self, node):
        if _uses_base_index(node.value):
            for t in node.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name) and _POS_NAMES.match(n.id):
                        self.add("D002", "error", node, f"base_index assigned to position '{n.id}'", _HINT_INDEX)
        self.generic_visit(node)

    # D003
    def _is_state(self, target) -> bool:
        root = _root_name(target)
        if root == "self" and isinstance(target, (ast.Attribute, ast.Subscript)):
            return True
        return root in self.module_names

    def visit_AugAssign(self, node):
        # Skip plain counters (`n += 1`); flag array accumulation and data-dependent sums.
        counter = not isinstance(node.target, ast.Subscript) and isinstance(node.value, ast.Constant)
        if self.func_depth and not self.guarded and not counter and self._is_state(node.target):
            self.add("D003", "warning", node, "accumulates into shared state", _HINT_REPLAY)
        self.generic_visit(node)

    def visit_Call(self, node):
        name = _call_name(node)
        if self.func_depth and not self.guarded and name in ("append", "extend") \
                and isinstance(node.func, ast.Attribute) and self._is_state(node.func.value):
            self.add("D003", "warning", node, f"'.{name}' on shared state", _HINT_REPLAY)
        if not self.guarded and name == "at" and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "add":
            self.add("D003", "warning", node, "np.add.at accumulation", _HINT_REPLAY)
        if name in _KNOB_SETTERS:
            self.add("D006", "warning", node, f"runtime knob set from code ({name})",
                     "set it in pipeline.yaml under stages[].runtime / egress")
        self.generic_visit(node)

    # D004
    def visit_Expr(self, node):
        if isinstance(node.value, ast.Call) and _call_name(node.value) == "publish_py":
            self.add("D004", "error", node, "publish_py() return code ignored",
                     "check rc != drava.DRAVA_SUCCESS and raise")
        self.generic_visit(node)


def lint_file(path: Path, app_dir: Path) -> list[LintIssue]:
    rel = str(path.relative_to(app_dir))
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return [LintIssue("E000", "error", rel, exc.lineno or 0, f"syntax error: {exc.msg}")]
    v = _Visitor(rel, text.splitlines())
    v.collect_module_names(tree)
    v.visit(tree)
    return v.issues


def _stage_files(app_dir: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """(stage_name, file) pairs, using the same rule as `drava-pipeline run`:
    stage1 -> app.py, stageN -> app_stageN.py if it exists, else app.py."""
    from .config import PipelineConfigError, load_pipeline_config

    cfg_path = app_dir / "pipeline.yaml"
    try:
        cfg = load_pipeline_config(cfg_path)
    except PipelineConfigError as exc:
        note = "no pipeline.yaml" if not cfg_path.is_file() else f"cannot read pipeline.yaml: {exc}"
        return [(p.stem, p) for p in sorted(app_dir.glob("app*.py"))], [f"{note}; linting app*.py"]
    out = []
    for s in cfg.stages:
        f = app_dir / f"app_{s.name}.py"
        out.append((s.name, f if s.name != "stage1" and f.is_file() else app_dir / "app.py"))
    return out, []


def lint_app(app_dir: str | Path) -> dict:
    """Lint an app directory. Returns a JSON-serializable report."""
    app = Path(app_dir).resolve()
    report: dict = {"ok": False, "app_dir": str(app), "files": [], "issues": [], "notes": []}
    if not app.is_dir():
        report["issues"].append(LintIssue("E000", "error", str(app), 0, "app dir not found").to_dict())
        return report

    stages, report["notes"] = _stage_files(app)
    files: list[Path] = []
    issues: list[LintIssue] = []
    for _, f in stages:
        if not f.is_file():
            issues.append(LintIssue("E001", "error", f.name, 0, "stage file not found"))
        elif f not in files:
            files.append(f)

    # Also lint local helper modules the stage files import (one level).
    for f in list(files):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                mods = [node.module]
            for m in mods:
                cand = app / (m.replace(".", "/") + ".py")
                inside = cand.relative_to(app).parts
                if cand.is_file() and cand not in files and not any(p in _SKIP_DIRS for p in inside):
                    files.append(cand)

    for f in files:
        issues += lint_file(f, app)

    if stages:
        name, last = stages[-1]
        if last.is_file() and "on_end_of_stream" not in last.read_text(encoding="utf-8"):
            issues.append(LintIssue(
                "D005", "warning", last.name, 1, f"last stage '{name}' has no on_end_of_stream hook",
                "if the stage produces a final result, write it in drava.run(func, on_end_of_stream=...)"))

    report["files"] = [str(f.relative_to(app)) for f in files]
    report["issues"] = [i.to_dict() for i in sorted(issues, key=lambda i: (i.file, i.line, i.rule))]
    report["ok"] = not any(i["level"] == "error" for i in report["issues"])
    return report
