"""Tests for datapi.contractcheck: JSON Schema export, record validation,
and generated executable contract tests."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from datapi.contractcheck import (
    generate_contract_test_file,
    load_records,
    schema_to_json_schema,
    validate_records,
    write_contract_artifacts,
)
from datapi.infer import infer_schema_from_records


def _schema():
    return infer_schema_from_records(
        [
            {"id": 1, "name": "Widget", "note": "hi", "active": True},
            {"id": 2, "name": "Gadget", "note": None, "active": False},
        ],
        resource_name="widget",
    )


class TestJsonSchemaExport(unittest.TestCase):
    def test_shape_and_required(self):
        js = schema_to_json_schema(_schema())
        self.assertEqual(js["type"], "object")
        self.assertIn("$schema", js)
        props = js["properties"]
        self.assertEqual(set(props), {"id", "name", "note", "active"})
        # 'note' observed null in one row -> nullable -> not required.
        self.assertIn("null", props["note"]["type"])
        self.assertNotIn("note", js["required"])
        self.assertIn("id", js["required"])
        self.assertTrue(js["additionalProperties"])

    def test_enum_and_format(self):
        schema = _schema()
        for f in schema.fields:
            if f.name == "active":
                f.enum_values = ["true", "false"]
        js = schema_to_json_schema(schema)
        self.assertEqual(js["properties"]["active"]["enum"], ["true", "false"])


class TestValidateRecords(unittest.TestCase):
    def test_clean_records_pass(self):
        schema = _schema()
        records = [{"id": 1, "name": "A", "note": "x", "active": True}]
        self.assertEqual(validate_records(schema, records), [])

    def test_violations(self):
        schema = _schema()
        records = [
            {"name": "A"},  # missing required id/name? name present; id missing
            {"id": "not-an-int", "name": "B", "active": True},
            {"id": 3, "name": "C", "note": 42, "active": True},
        ]
        violations = validate_records(schema, records)
        rules = {(v["record"], v["field"], v["rule"]) for v in violations}
        self.assertIn((0, "id", "required"), rules)
        self.assertIn((1, "id", "type"), rules)
        self.assertIn((2, "note", "type"), rules)

    def test_enum_violation(self):
        schema = _schema()
        for f in schema.fields:
            if f.name == "name":
                f.enum_values = ["Widget", "Gadget"]
        violations = validate_records(
            schema, [{"id": 1, "name": "Other", "active": True}]
        )
        self.assertTrue(any(v["rule"] == "enum" and v["field"] == "name" for v in violations))

    def test_nullability(self):
        schema = _schema()
        for f in schema.fields:
            f.nullable = False
            f.non_null_count = 1
        violations = validate_records(
            schema, [{"id": 1, "name": "A", "note": None, "active": True}]
        )
        self.assertTrue(any(v["rule"] == "nullable" for v in violations))


class TestGeneratedContractTests(unittest.TestCase):
    def test_generated_file_runs_and_passes(self):
        schema = _schema()
        source = generate_contract_test_file(schema)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "test_contract.py"
            path.write_text(source)
            # Generated module must be valid Python and its tests must pass.
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "test_contract", "-v"],
                cwd=td,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OK", proc.stderr)

    def test_generated_file_detects_bad_records(self):
        schema = _schema()
        source = generate_contract_test_file(schema)
        # Corrupt an embedded sample record's type, then the generated
        # suite must fail — proving the validator actually checks.
        bad = source.replace("'id': 1", "'id': 'one'", 1)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "test_contract.py").write_text(bad)
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "test_contract"],
                cwd=td,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0)


class TestArtifactsAndLoading(unittest.TestCase):
    def test_write_contract_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            names = write_contract_artifacts(_schema(), Path(td))
            self.assertEqual(sorted(names), ["contract.schema.json", "test_contract.py"])
            js = json.loads((Path(td) / "contract.schema.json").read_text())
            self.assertEqual(js["type"], "object")
            self.assertTrue((Path(td) / "test_contract.py").read_text().startswith('"""'))

    def test_load_records_csv_and_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            csv_path = root / "data.csv"
            csv_path.write_text("id,name\n1,Widget\n2,Gadget\n")
            records = load_records(csv_path)
            self.assertEqual(records[0]["id"], 1)  # normalized, not "1"
            self.assertEqual(len(records), 2)

            json_path = root / "data.json"
            json_path.write_text(json.dumps([{"id": 1, "name": "W"}]))
            self.assertEqual(load_records(json_path), [{"id": 1, "name": "W"}])

            with self.assertRaises(ValueError):
                load_records(root / "data.txt")


if __name__ == "__main__":
    unittest.main()
