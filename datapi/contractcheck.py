"""Executable contract artifacts: JSON Schema export, generated contract
tests, and in-process record validation.

Given a :class:`~datapi.infer.SchemaDef` (e.g. a subscription baseline or
a drift job's observed schema) this module produces:

- ``contract.schema.json`` — a JSON Schema (draft 2020-12) describing the
  contract, usable by any JSON Schema validator in any language.
- ``test_contract.py`` — a self-contained stdlib ``unittest`` module that
  validates embedded sample records against the contract. Runnable via
  ``python3 -m unittest test_contract.py`` with zero dependencies.
- :func:`validate_records` — in-process validation returning structured
  violations, used by ``datapi contract-check`` and drift artifacts.
"""

import csv
import json
import pprint
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from datapi.infer import FieldDef, SchemaDef

_JSON_TYPES = {
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
    "string": "string",
}

_MAX_EMBEDDED_RECORDS = 50


def _field_json_schema(field: FieldDef) -> Dict[str, Any]:
    json_type = _JSON_TYPES.get(field.openapi_type, "string")
    out: Dict[str, Any] = {"type": json_type}
    if field.nullable:
        out["type"] = [json_type, "null"]
    if field.openapi_format:
        out["format"] = field.openapi_format
    if field.enum_values:
        out["enum"] = list(field.enum_values)
    if field.description:
        out["description"] = field.description
    return out


def schema_to_json_schema(schema: SchemaDef) -> Dict[str, Any]:
    """Exports a SchemaDef as a JSON Schema draft 2020-12 document."""
    properties: Dict[str, Any] = {}
    required: List[str] = []
    for f in schema.fields:
        properties[f.name] = _field_json_schema(f)
        if not f.nullable and f.non_null_count != 0:
            required.append(f.name)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": schema.resource_name,
        "type": "object",
        "properties": properties,
        "required": required,
        # Contracts describe what consumers may rely on; providers may add
        # fields without breaking them.
        "additionalProperties": True,
    }


def _type_matches(python_type: str, value: Any) -> bool:
    if python_type == "bool":
        return isinstance(value, bool)
    if python_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if python_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    # str, datetime, date all surface as JSON strings.
    return isinstance(value, str)


def validate_records(
    schema: SchemaDef, records: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Validates records against a SchemaDef; returns violation dicts.

    Each violation: ``{record, field, rule, expected, actual}`` where
    ``rule`` is one of ``required``, ``nullable``, ``type``, ``enum``.
    """
    violations: List[Dict[str, Any]] = []
    for idx, record in enumerate(records):
        for f in schema.fields:
            if f.name not in record:
                if not f.nullable and f.non_null_count != 0:
                    violations.append(
                        {
                            "record": idx,
                            "field": f.name,
                            "rule": "required",
                            "expected": "present",
                            "actual": "missing",
                        }
                    )
                continue
            value = record[f.name]
            if value is None:
                if not f.nullable:
                    violations.append(
                        {
                            "record": idx,
                            "field": f.name,
                            "rule": "nullable",
                            "expected": "non-null",
                            "actual": None,
                        }
                    )
                continue
            if not _type_matches(f.python_type, value):
                violations.append(
                    {
                        "record": idx,
                        "field": f.name,
                        "rule": "type",
                        "expected": f.python_type,
                        "actual": type(value).__name__,
                    }
                )
                continue
            if f.enum_values and value not in f.enum_values:
                violations.append(
                    {
                        "record": idx,
                        "field": f.name,
                        "rule": "enum",
                        "expected": list(f.enum_values),
                        "actual": value,
                    }
                )
    return violations


# Compact validator embedded in generated test files. Self-contained
# stdlib; mirrors validate_records semantics against the JSON Schema.
_GENERATED_VALIDATOR = '''\
import json
import unittest

SCHEMA = __SCHEMA_JSON__


def _type_ok(json_type, value):
    types = json_type if isinstance(json_type, list) else [json_type]
    if value is None:
        return "null" in types
    for t in types:
        if t == "null":
            continue
        if t == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if t == "boolean" and isinstance(value, bool):
            return True
        if t == "string" and isinstance(value, str):
            return True
    return False


def _violations(records):
    props = SCHEMA.get("properties", {})
    required = set(SCHEMA.get("required", []))
    out = []
    for idx, record in enumerate(records):
        for name in required:
            if name not in record:
                out.append("record %d: missing required field %r" % (idx, name))
        for name, spec in props.items():
            if name not in record:
                continue
            value = record[name]
            if not _type_ok(spec.get("type", "string"), value):
                out.append("record %d: field %r has wrong type" % (idx, name))
            enum = spec.get("enum")
            if enum is not None and value is not None and value not in enum:
                out.append("record %d: field %r value %r not in enum" % (idx, name, value))
    return out


SAMPLE_RECORDS = __RECORDS_JSON__


class ContractTests(unittest.TestCase):
    def test_sample_records_conform(self):
        self.assertEqual(_violations(SAMPLE_RECORDS), [])

    def test_schema_is_valid_json_schema_shape(self):
        self.assertEqual(SCHEMA.get("type"), "object")
        self.assertIn("properties", SCHEMA)
        self.assertIsInstance(SCHEMA.get("required", []), list)


if __name__ == "__main__":
    unittest.main()
'''


def generate_contract_test_file(
    schema: SchemaDef,
    sample_records: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Generates a self-contained stdlib unittest module for the contract.

    ``sample_records`` (typically ``schema.sample_records``) are embedded
    so the generated tests are executable immediately; cap at
    ``_MAX_EMBEDDED_RECORDS``.
    """
    records = list(sample_records if sample_records is not None else schema.sample_records)
    records = records[:_MAX_EMBEDDED_RECORDS]
    json_schema = schema_to_json_schema(schema)
    # pformat emits Python literals (True/False/None), not JSON — the
    # generated module must be valid Python.
    source = _GENERATED_VALIDATOR.replace(
        "__SCHEMA_JSON__", pprint.pformat(json_schema, width=100, sort_dicts=False)
    ).replace("__RECORDS_JSON__", pprint.pformat(records, width=100))
    return (
        '"""Auto-generated contract tests for %s.\n\n'
        "Regenerate with ``datapi contract-check`` or a drift job; do not\n"
        'edit by hand."""\n\n' % schema.resource_name
    ) + source


def write_contract_artifacts(
    schema: SchemaDef,
    out_dir: Path,
    sample_records: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Writes ``contract.schema.json`` + ``test_contract.py``; returns names."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    names = []
    schema_path = out_dir / "contract.schema.json"
    schema_path.write_text(
        json.dumps(schema_to_json_schema(schema), indent=2) + "\n", encoding="utf-8"
    )
    names.append(schema_path.name)
    test_path = out_dir / "test_contract.py"
    test_path.write_text(
        generate_contract_test_file(schema, sample_records), encoding="utf-8"
    )
    names.append(test_path.name)
    return names


def _coerce_csv_value(value: Any) -> Any:
    """Coerces CSV cell strings to the types inference would assign."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    if s == "":
        return None
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if re.fullmatch(r"[-+]?\d+", s):
        try:
            return int(s)
        except ValueError:
            return s
    if re.fullmatch(r"[-+]?\d*\.\d+", s):
        try:
            return float(s)
        except ValueError:
            return s
    return s


def load_records(path: Path, limit: int = 1000) -> List[Dict[str, Any]]:
    """Loads records from a .csv or .json file.

    CSV cells are coerced (``"1"`` -> ``1``, ``"true"`` -> ``True``) so
    they can be validated against typed contract fields; JSON records
    keep their native types.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with open(path, mode="r", encoding="utf-8-sig") as f:
            return [
                {k: _coerce_csv_value(v) for k, v in row.items()}
                for row in list(csv.DictReader(f))[:limit]
            ]
    if suffix == ".json":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, list):
                    data = v
                    break
            else:
                data = [data]
        if not isinstance(data, list):
            raise ValueError("JSON data must be a list of objects")
        return [r for r in data[:limit] if isinstance(r, dict)]
    raise ValueError(f"unsupported data file: {path.suffix} (use .csv or .json)")
