"""Validate a pipeline.yaml against schema/pipeline.schema.json."""

from __future__ import annotations

import difflib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from .config import (
    PipelineConfigError,
    load_pipeline_config,
    load_yaml,
    validate_pipeline,
)

SCHEMA_PATH = Path(__file__).resolve().parents[3] / "schema" / "pipeline.schema.json"


@dataclass
class Issue:
    level: str  # "error" or "warning"
    path: str   # JSON pointer, e.g. "/stages/1/egress/subject"
    message: str
    hint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        s = f"{self.level}: {self.path or '/'}: {self.message}"
        return f"{s} (hint: {self.hint})" if self.hint else s


def load_schema(path: Path | str | None = None) -> dict:
    p = Path(path) if path else SCHEMA_PATH
    if not p.is_file():
        raise PipelineConfigError(f"pipeline schema not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


# Small JSON Schema subset validator. jsonschema is not on every JLSE Python.
_TYPE_NAMES = {dict: "object", list: "array", str: "string", bool: "boolean",
               int: "integer", float: "number", type(None): "null"}


def _type_name(value: Any) -> str:
    return _TYPE_NAMES.get(type(value), type(value).__name__)


def _is_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _resolve(schema: dict, root: dict) -> dict:
    ref = schema.get("$ref")
    if not ref:
        return schema
    if not ref.startswith("#/"):
        raise PipelineConfigError(f"unsupported $ref: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _ptr(base: str, key: Any) -> str:
    return f"{base}/{str(key).replace('~', '~0').replace('/', '~1')}"


def _check(value: Any, schema: dict, root: dict, path: str, out: list[Issue]):
    schema = _resolve(schema, root)

    expected = schema.get("type")
    if expected and not _is_type(value, expected):
        default = schema.get("default")
        hint = f"e.g. {json.dumps(default)}" if default is not None else ""
        out.append(Issue("error", path, f"expected {expected}, got {_type_name(value)}", hint))
        return

    if "enum" in schema and value not in schema["enum"]:
        choices = ", ".join(json.dumps(c) for c in schema["enum"])
        close = difflib.get_close_matches(str(value), [str(c) for c in schema["enum"]], n=1)
        hint = f"did you mean {json.dumps(close[0])}?" if close else f"one of {choices}"
        out.append(Issue("error", path, f"{json.dumps(value)} is not one of {choices}", hint))

    if "minimum" in schema and _is_type(value, "number") and value < schema["minimum"]:
        out.append(Issue("error", path, f"{value} is below the minimum {schema['minimum']}"))

    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            out.append(Issue("error", path, f"needs at least {schema['minItems']} item(s)"))
        for i, item in enumerate(value):
            if "items" in schema:
                _check(item, schema["items"], root, _ptr(path, i), out)

    if isinstance(value, dict):
        props: dict = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                out.append(Issue("error", path, f"missing required key '{req}'"))
        for key, sub in value.items():
            if key in props:
                _check(sub, props[key], root, _ptr(path, key), out)
            elif props:
                # Unknown keys are allowed (forward compat) but usually typos.
                close = difflib.get_close_matches(str(key), list(props), n=1, cutoff=0.6)
                strict = schema.get("additionalProperties", True) is False
                out.append(Issue(
                    "error" if strict else "warning", _ptr(path, key),
                    f"unknown key '{key}'" + ("" if strict else " (ignored by Drava)"),
                    f"did you mean '{close[0]}'?" if close else ""))


def validate_against_schema(data: Any, schema: Optional[dict] = None) -> list[Issue]:
    schema = schema or load_schema()
    issues: list[Issue] = []
    _check(data, schema, schema, "", issues)
    return issues


def validate_report(path: Path | str, schema: Optional[dict] = None) -> dict:
    """Schema + wiring check. Config problems become issues; never raises for them."""
    report: dict = {"ok": False, "path": str(path), "pipeline": None, "transport": None,
                    "stages": [], "errors": [], "warnings": []}

    def add(issue: Issue):
        report["errors" if issue.level == "error" else "warnings"].append(issue.to_dict())

    try:
        raw = load_yaml(path)
    except PipelineConfigError as exc:
        add(Issue("error", "", str(exc)))
        return report
    except Exception as exc:  # noqa: BLE001
        add(Issue("error", "", f"cannot parse YAML: {exc}"))
        return report

    for issue in validate_against_schema(raw, schema):
        add(issue)

    if not report["errors"]:
        try:
            cfg = load_pipeline_config(path)
            report.update(pipeline=cfg.name, transport=cfg.transport_type, stages=cfg.stage_names)
            for w in validate_pipeline(cfg):
                add(Issue("warning", "/stages", w))
        except PipelineConfigError as exc:
            msg = str(exc).removeprefix(f"{path}: ")
            hint = ("make the upstream egress stream/subject equal the downstream ingress"
                    if "broken wiring" in msg else "")
            add(Issue("error", "/stages", msg, hint))

    report["ok"] = not report["errors"]
    return report
