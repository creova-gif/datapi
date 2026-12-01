"""OpenAPI import tests: spec -> SchemaDef derivation and generate wiring."""

import json
import tempfile
import unittest
from pathlib import Path

from datapi.cli import build_parser
from datapi.openapi_import import (
    YAML_AVAILABLE,
    load_openapi_spec,
    schemas_from_openapi_file,
    schemas_from_spec,
)


def _media(schema):
    return {"content": {"application/json": {"schema": schema}}}


SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "Catalog", "version": "1.0.0"},
    "paths": {
        "/widgets": {
            "get": {"responses": {"200": _media({"$ref": "#/components/schemas/Widget"})}},
            "post": {
                "requestBody": _media({"$ref": "#/components/schemas/WidgetCreate"}),
                "responses": {"201": {"description": "created"}},
            },
        },
        "/widgets/{id}": {
            "get": {"responses": {"200": _media({"$ref": "#/components/schemas/Widget"})}},
            "patch": {
                "requestBody": _media({"$ref": "#/components/schemas/WidgetUpdate"}),
                "responses": {"200": _media({"$ref": "#/components/schemas/Widget"})},
            },
            "delete": {"responses": {"204": {"description": "deleted"}}},
        },
        "/customers": {
            "get": {"responses": {"200": _media({"$ref": "#/components/schemas/Customer"})}},
        },
        "/orders": {
            "post": {
                "requestBody": _media({"$ref": "#/components/schemas/Order"}),
                "responses": {"201": {"description": "created"}},
            },
        },
        "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
        "/v2/reports": {
            "get": {"responses": {"200": _media({"$ref": "#/components/schemas/Report"})}},
        },
    },
    "components": {
        "schemas": {
            "Widget": {
                "type": "object",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "integer", "format": "int64"},
                    "name": {"type": "string"},
                    "price": {"type": "number", "format": "double"},
                    "inStock": {"type": "boolean"},
                    "createdAt": {"type": "string", "format": "date-time"},
                    "birthDate": {"type": "string", "format": "date"},
                    "sku": {"type": "string", "format": "uuid"},
                    "contactEmail": {"type": "string", "format": "email"},
                    "status": {"type": "string", "enum": ["active", "archived"]},
                    "metadata": {"type": "object"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "address": {"$ref": "#/components/schemas/Address"},
                },
            },
            "WidgetCreate": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string"},
                    "price": {"type": "number"},
                },
            },
            "WidgetUpdate": {
                "type": "object",
                "properties": {"price": {"type": "number"}},
            },
            "Customer": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string"},
                    "displayName": {"type": "string"},
                },
            },
            "Order": {
                "type": "object",
                "required": ["id", "customerId", "total"],
                "properties": {
                    "id": {"type": "integer"},
                    "customerId": {"type": "integer"},
                    "total": {"type": "number"},
                    "note": {"type": ["string", "null"]},
                },
            },
            "Address": {
                "type": "object",
                "properties": {"street": {"type": "string"}},
            },
            "Report": {
                "type": "object",
                "properties": {"title": {"type": "string"}},
            },
        }
    },
}


class TestSchemasFromSpec(unittest.TestCase):
    def setUp(self):
        self.schemas = schemas_from_spec(SPEC)
        self.by_name = {s.resource_name: s for s in self.schemas}

    def test_derives_resources_from_paths(self):
        self.assertEqual(
            sorted(self.by_name), ["customer", "order", "report", "widget"]
        )

    def test_write_operation_schema_preferred(self):
        widget = self.by_name["widget"]
        names = [f.name for f in widget.fields]
        # WidgetCreate (POST body) wins over Widget (GET response); the id
        # field is carried over from the read model so /{id} routes work.
        self.assertEqual(names, ["id", "name", "price"])
        self.assertEqual(widget.primary_key, "id")

    def test_patch_body_does_not_override_post(self):
        widget = self.by_name["widget"]
        # First write candidate for /widgets is POST WidgetCreate.
        self.assertNotIn("in_stock", [f.name for f in widget.fields])

    def test_field_type_mapping(self):
        spec = {
            "paths": {
                "/items": {
                    "get": {
                        "responses": {
                            "200": _media(
                                {
                                    "type": "object",
                                    "properties": {
                                        "i": {"type": "integer"},
                                        "n": {"type": "number"},
                                        "b": {"type": "boolean"},
                                        "s": {"type": "string"},
                                        "dt": {"type": "string", "format": "date-time"},
                                        "d": {"type": "string", "format": "date"},
                                        "u": {"type": "string", "format": "uuid"},
                                        "e": {"type": "string", "format": "email"},
                                        "o": {"type": "object"},
                                        "a": {"type": "array"},
                                    },
                                }
                            )
                        }
                    }
                }
            }
        }
        (schema,) = schemas_from_spec(spec)
        types = {f.name: (f.python_type, f.openapi_type, f.openapi_format) for f in schema.fields}
        self.assertEqual(types["i"], ("int", "integer", "int64"))
        self.assertEqual(types["n"], ("float", "number", "float"))
        self.assertEqual(types["b"], ("bool", "boolean", None))
        self.assertEqual(types["s"], ("str", "string", None))
        self.assertEqual(types["dt"], ("datetime", "string", "date-time"))
        self.assertEqual(types["d"], ("date", "string", "date"))
        self.assertEqual(types["u"], ("str", "string", "uuid"))
        self.assertEqual(types["e"], ("str", "string", "email"))
        self.assertEqual(types["o"], ("str", "string", None))
        self.assertEqual(types["a"], ("str", "string", None))

    def test_camel_case_fields_become_snake_case(self):
        customer = self.by_name["customer"]
        self.assertIn("display_name", [f.name for f in customer.fields])

    def test_primary_key_detection(self):
        customer = self.by_name["customer"]
        pk = [f for f in customer.fields if f.is_primary_key]
        self.assertEqual(len(pk), 1)
        self.assertEqual(pk[0].name, "id")
        self.assertEqual(customer.primary_key, "id")

    def test_nullable_from_required_and_null_type(self):
        order = self.by_name["order"]
        by_name = {f.name: f for f in order.fields}
        self.assertFalse(by_name["id"].nullable)
        self.assertFalse(by_name["customer_id"].nullable)
        self.assertTrue(by_name["note"].nullable)  # type ["string", "null"]

    def test_enum_values_carried(self):
        spec = {
            "paths": {
                "/things": {
                    "get": {
                        "responses": {
                            "200": _media(
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "enum": ["a", "b"]}
                                    },
                                }
                            )
                        }
                    }
                }
            }
        }
        (schema,) = schemas_from_spec(spec)
        self.assertEqual(schema.fields[0].enum_values, ["a", "b"])

    def test_version_prefix_and_param_segments_skipped(self):
        self.assertIn("report", self.by_name)
        self.assertEqual(self.by_name["report"].plural_name, "reports")

    def test_foreign_keys_inferred_across_resources(self):
        order = self.by_name["order"]
        self.assertTrue(order.foreign_keys)
        fk = order.foreign_keys[0]
        self.assertEqual(fk.field_name, "customer_id")
        self.assertEqual(fk.target_resource, "customer")

    def test_paths_without_schemas_ignored(self):
        self.assertNotIn("health", self.by_name)

    def test_inline_schema_without_ref(self):
        spec = {
            "paths": {
                "/gadgets": {
                    "get": {
                        "responses": {
                            "200": _media(
                                {
                                    "type": "object",
                                    "properties": {"id": {"type": "integer"}},
                                }
                            )
                        }
                    }
                }
            }
        }
        (schema,) = schemas_from_spec(spec)
        self.assertEqual(schema.resource_name, "gadget")
        self.assertEqual(schema.primary_key, "id")


class TestSpecLoading(unittest.TestCase):
    def test_load_json_spec(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "spec.json"
            p.write_text(json.dumps(SPEC), encoding="utf-8")
            spec = load_openapi_spec(p)
            self.assertEqual(spec["openapi"], "3.0.3")
            schemas = schemas_from_openapi_file(p)
            self.assertIn("widget", {s.resource_name for s in schemas})

    def test_load_yaml_spec(self):
        if not YAML_AVAILABLE:
            self.skipTest("PyYAML not installed")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "spec.yaml"
            p.write_text(
                "openapi: 3.0.0\npaths:\n  /widgets:\n"
                "    get:\n      responses:\n        '200':\n"
                "          content:\n            application/json:\n"
                "              schema:\n"
                "                type: object\n"
                "                properties:\n"
                "                  id: {type: integer}\n",
                encoding="utf-8",
            )
            schemas = schemas_from_openapi_file(p)
            self.assertEqual(schemas[0].resource_name, "widget")

    def test_yaml_requires_pyyaml(self):
        if YAML_AVAILABLE:
            self.skipTest("PyYAML installed")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "spec.yaml"
            p.write_text("openapi: 3.0.0\npaths: {}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_openapi_spec(p)

    def test_rejects_non_openapi_document(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "data.json"
            p.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_openapi_spec(p)

    def test_rejects_unknown_suffix(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "spec.toml"
            p.write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_openapi_spec(p)


class TestGenerateFromOpenapi(unittest.TestCase):
    def test_generate_emits_crud_project(self):
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            spec_path = td / "catalog.json"
            spec_path.write_text(json.dumps(SPEC), encoding="utf-8")
            out_dir = td / "out"
            args = parser.parse_args(
                ["generate", "--openapi", str(spec_path), "--out", str(out_dir)]
            )
            args.func(args)
            main_py = (out_dir / "app" / "main.py").read_text(encoding="utf-8")
            self.assertIn('/widgets', main_py)
            self.assertIn('/orders', main_py)
            self.assertIn('/customers', main_py)
            self.assertIn('/reports', main_py)
            self.assertIn("display_name", main_py)
            self.assertIn("customer_id", main_py)

    def test_generate_without_data_or_openapi_rejected(self):
        parser = build_parser()
        args = parser.parse_args(["generate"])
        with self.assertRaises(SystemExit):
            args.func(args)

    def test_generate_openapi_bad_spec_exits(self):
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text(json.dumps({"nope": 1}), encoding="utf-8")
            args = parser.parse_args(["generate", "--openapi", str(p)])
            with self.assertRaises(SystemExit):
                args.func(args)


if __name__ == "__main__":
    unittest.main()
