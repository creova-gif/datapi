"""Tests for datapi.templates: contract template catalog + integration spec."""

import unittest

from datapi.infer import infer_schema_from_records
from datapi.planner import create_api_plan
from datapi.templates import (
    apply_templates,
    build_integration_spec,
    get_template,
    list_templates,
    template_field_defs,
)


def _schema():
    return infer_schema_from_records(
        [{"id": 1, "name": "Widget", "price": 9.99}],
        resource_name="widget",
    )


class TestTemplateCatalog(unittest.TestCase):
    def test_list_and_get(self):
        names = list_templates()
        self.assertIn("audit", names)
        self.assertIn("money", names)
        spec = get_template("audit")
        self.assertIn("created_at", [f["name"] for f in spec["fields"]])
        with self.assertRaises(ValueError):
            get_template("nonexistent")

    def test_field_defs(self):
        defs = template_field_defs("money")
        self.assertEqual([f.name for f in defs], ["amount_cents", "currency"])
        self.assertEqual(defs[0].python_type, "int")
        self.assertEqual(defs[1].openapi_type, "string")


class TestApplyTemplates(unittest.TestCase):
    def test_fields_merged_and_deduped(self):
        schema = _schema()
        original_field_count = len(schema.fields)
        merged = apply_templates(schema, ["audit", "money"])
        names = [f.name for f in merged.fields]
        self.assertIn("created_at", names)
        self.assertIn("amount_cents", names)
        self.assertEqual(len(merged.fields), original_field_count + 6)
        # Original schema untouched.
        self.assertNotIn("created_at", [f.name for f in schema.fields])

    def test_existing_fields_win(self):
        schema = _schema()
        # 'version' collides with optimistic-lock template.
        merged = apply_templates(schema, ["optimistic-lock"])
        versions = [f for f in merged.fields if f.name == "version"]
        self.assertEqual(len(versions), 1)

    def test_unknown_template_rejected(self):
        with self.assertRaises(ValueError):
            apply_templates(_schema(), ["bogus"])

    def test_conventions_tracked(self):
        merged = apply_templates(_schema(), ["audit", "soft-delete"])
        self.assertIn("audit-trail", merged._template_conventions)
        self.assertIn("soft-delete", merged._template_conventions)


class TestIntegrationSpec(unittest.TestCase):
    def test_spec_shape(self):
        schema = apply_templates(_schema(), ["audit"])
        plan = create_api_plan(schema, auth_enabled=True)
        spec = build_integration_spec(plan)
        self.assertEqual(spec["spec_version"], "1.0")
        self.assertTrue(spec["auth"]["enabled"])
        self.assertEqual(spec["auth"]["header"], "X-API-Key")
        self.assertIn("offset", spec["pagination"]["styles"])
        self.assertEqual(spec["errors"]["format"], "rfc7807")
        self.assertIn("audit-trail", spec["conventions"])
        resource = spec["resources"][0]
        self.assertEqual(resource["path"], "/widgets")
        field_names = [f["name"] for f in resource["fields"]]
        self.assertIn("created_at", field_names)
        pk = next(f for f in resource["fields"] if f["name"] == "id")
        self.assertTrue(pk["primary_key"])

    def test_spec_without_templates(self):
        plan = create_api_plan(_schema())
        spec = build_integration_spec(plan)
        self.assertNotIn("audit-trail", spec["conventions"])
        self.assertFalse(spec["auth"]["enabled"])


if __name__ == "__main__":
    unittest.main()
