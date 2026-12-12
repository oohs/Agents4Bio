"""Strict JSON Schema (Draft 2020-12 subset) validator for all Agents-for-Biology YAML/JSON records."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any


def _matches_type(val: Any, expected: str) -> bool:
    if expected == "null":
        return val is None
    if expected == "boolean":
        return isinstance(val, bool)
    if expected == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == "string":
        return isinstance(val, str)
    if expected == "array":
        return isinstance(val, list)
    if expected == "object":
        return isinstance(val, dict)
    return True


def validate_against_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Recursively validate a parsed YAML/JSON object against a schema/v0.1/*.schema.json definition."""
    errors: list[str] = []

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected constant {schema['const']!r}, got {instance!r}")
        return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in allowed enum {schema['enum']}")
        return errors

    if "type" in schema:
        allowed_types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(instance, t) for t in allowed_types):
            errors.append(f"{path}: value {instance!r} does not match expected type(s) {allowed_types}")
            return errors

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength={schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: string exceeds maxLength={schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: string {instance!r} does not match pattern {schema['pattern']!r}")

    elif isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: {instance} > maximum {schema['maximum']}")

    elif isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: array has {len(instance)} items, minItems={schema['minItems']}")
        if "items" in schema:
            item_schema = schema["items"]
            for idx, elem in enumerate(instance):
                errors.extend(validate_against_schema(elem, item_schema, f"{path}[{idx}]"))

    elif isinstance(instance, dict):
        req = schema.get("required", [])
        for rkey in req:
            if rkey not in instance:
                errors.append(f"{path}: missing required property '{rkey}'")

        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(instance.keys()) - set(props.keys())
            if extra:
                errors.append(f"{path}: disallowed additional properties {sorted(extra)}")

        for key, val in instance.items():
            if key in props:
                errors.extend(validate_against_schema(val, props[key], f"{path}.{key}"))

    if "allOf" in schema:
        for sub_schema in schema["allOf"]:
            errors.extend(validate_against_schema(instance, sub_schema, path))

    if "if" in schema:
        if not validate_against_schema(instance, schema["if"], path):
            if "then" in schema:
                errors.extend(validate_against_schema(instance, schema["then"], path))
        elif "else" in schema:
            errors.extend(validate_against_schema(instance, schema["else"], path))

    return errors


def load_and_validate(data: Any, schema_filename: str, repo_root: Path) -> list[str]:
    schema_path = repo_root / "schema" / "v0.1" / schema_filename
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return validate_against_schema(data, schema)
