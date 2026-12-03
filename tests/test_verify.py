"""Tests for datapi.verify: mock contract server + generated SDK roundtrip."""

import unittest
from unittest import mock

from datapi.infer import infer_schema_from_records
from datapi.sdk_generator import generate_typescript_sdk
from datapi.planner import create_api_plan
from datapi.verify import (
    _MockServer,
    _node_available,
    _pk_field,
    verify_contract,
    verify_typescript,
)


def _schema_and_records():
    records = [
        {"id": 1, "name": "Widget", "note": "hi", "active": True},
        {"id": 2, "name": "Gadget", "note": "yo", "active": False},
    ]
    schema = infer_schema_from_records(records, resource_name="widget")
    return schema, records


class TestVerifyContract(unittest.TestCase):
    def test_full_roundtrip_passes(self):
        schema, records = _schema_and_records()
        result = verify_contract(schema, records)
        self.assertTrue(result["ok"], result["checks"])
        names = {c["name"] for c in result["checks"]}
        self.assertTrue(
            {
                "contract_records",
                "sdk_health",
                "sdk_list",
                "sdk_get",
                "sdk_update",
                "sdk_create",
                "sdk_create_contract",
                "sdk_delete",
            }
            <= names
        )
        self.assertEqual(result["violations"], 0)
        self.assertIsNone(result["sdk_error"])

    def test_contract_violations_fail_check(self):
        schema, records = _schema_and_records()
        bad = [dict(r) for r in records]
        bad[0]["id"] = "not-an-int"
        result = verify_contract(schema, bad)
        self.assertFalse(result["ok"])
        contract_check = next(c for c in result["checks"] if c["name"] == "contract_records")
        self.assertFalse(contract_check["ok"])
        self.assertGreater(result["violations"], 0)

    def test_missing_pk_skips_id_checks(self):
        records = [{"name": "Widget", "note": "hi"}]
        schema = infer_schema_from_records(records, resource_name="widget")
        # Force no primary key and no 'id' field.
        schema.primary_key = None
        for f in schema.fields:
            f.is_primary_key = False
        self.assertIsNone(_pk_field(schema))
        result = verify_contract(schema, records)
        names = {c["name"] for c in result["checks"]}
        self.assertIn("sdk_list", names)
        self.assertIn("sdk_create", names)
        self.assertNotIn("sdk_get", names)
        self.assertNotIn("sdk_update", names)

    def test_empty_records_still_verifies_transport(self):
        schema, records = _schema_and_records()
        result = verify_contract(schema, [])
        # No records -> contract check vacuously passes, pk checks skipped.
        names = {c["name"] for c in result["checks"]}
        self.assertIn("sdk_health", names)
        self.assertIn("sdk_list", names)
        self.assertNotIn("sdk_get", names)


class TestVerifyTypeScript(unittest.TestCase):
    def test_ts_sdk_has_no_self_referential_alias(self):
        # Regression: the generator used to emit `export const XClient =
        # XClient;` for the primary resource — a SyntaxError in Node.
        schema, _ = _schema_and_records()
        source = generate_typescript_sdk(create_api_plan(schema))
        class_name = f"{schema.resource_name.capitalize()}Client"
        self.assertNotIn(f"export const {class_name} = {class_name};", source)

    def test_skips_cleanly_without_node(self):
        schema, records = _schema_and_records()
        with mock.patch("datapi.verify._node_available", return_value=False):
            result = verify_typescript(schema, records)
        self.assertTrue(result["skipped"])
        self.assertEqual(result["checks"], [])
        self.assertTrue(result["ok"])

    @unittest.skipUnless(_node_available(), "node not on PATH")
    def test_full_roundtrip_passes(self):
        schema, records = _schema_and_records()
        result = verify_typescript(schema, records)
        self.assertTrue(result["ok"], result["checks"])
        names = {c["name"] for c in result["checks"]}
        self.assertTrue(
            {
                "ts_health",
                "ts_list",
                "ts_get",
                "ts_update",
                "ts_create",
                "ts_create_contract",
                "ts_delete",
            }
            <= names
        )
        self.assertIsNone(result["sdk_error"])

    @unittest.skipUnless(_node_available(), "node not on PATH")
    def test_missing_pk_skips_id_checks(self):
        records = [{"name": "Widget", "note": "hi"}]
        schema = infer_schema_from_records(records, resource_name="widget")
        schema.primary_key = None
        for f in schema.fields:
            f.is_primary_key = False
        result = verify_typescript(schema, records)
        names = {c["name"] for c in result["checks"]}
        self.assertIn("ts_list", names)
        self.assertIn("ts_create", names)
        self.assertNotIn("ts_get", names)
        self.assertNotIn("ts_update", names)


class TestMockServer(unittest.TestCase):
    def test_server_context_manager(self):
        schema, records = _schema_and_records()
        with _MockServer(schema, records) as server:
            self.assertTrue(server.url.startswith("http://127.0.0.1:"))
            self.assertEqual(len(server.store), 2)
        # Store is a deepcopy — caller's records untouched by CRUD.
        self.assertEqual(len(records), 2)


if __name__ == "__main__":
    unittest.main()
