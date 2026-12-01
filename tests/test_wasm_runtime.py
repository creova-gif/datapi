"""Tests for the Studio Pyodide WASM runtime (stdlib-only, runs natively too)."""

import importlib.util
import json
import unittest
from pathlib import Path

_RUNTIME_PATH = (
    Path(__file__).resolve().parent.parent / "datapi" / "studio" / "wasm_runtime.py"
)


def _load_runtime():
    spec = importlib.util.spec_from_file_location("datapi_wasm_runtime", _RUNTIME_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SPEC = {
    "service": "customers-api",
    "plural": "customers",
    "pk": "customer_id",
    "fields": [
        {"name": "customer_id", "type": "str"},
        {"name": "name", "type": "str"},
        {"name": "balance", "type": "float"},
        {"name": "is_active", "type": "bool"},
        {"name": "plan_tier", "type": "str"},
    ],
    "records": [
        {"customer_id": "c1", "name": "Alice", "balance": "100.5", "is_active": "true", "plan_tier": "pro"},
        {"customer_id": "c2", "name": "Bob", "balance": "50.0", "is_active": "false", "plan_tier": "starter"},
        {"customer_id": "c3", "name": "Carol", "balance": "200.0", "is_active": "true", "plan_tier": "enterprise"},
    ],
    "dataset_source": "customers.csv",
    "numeric_field": "balance",
    "category_field": "plan_tier",
}


def _req(runtime, method, path, body=""):
    return json.loads(runtime.handle_request(method, path, body))


class TestWasmRuntime(unittest.TestCase):
    def setUp(self):
        self.runtime = _load_runtime()
        self.runtime.configure(json.dumps(SPEC))

    def test_healthz(self):
        env = _req(self.runtime, "GET", "/healthz")
        self.assertEqual(env["status"], 200)
        self.assertEqual(env["body"]["records"], 3)
        self.assertEqual(env["body"]["service"], "customers-api")

    def test_records_alias(self):
        env = _req(self.runtime, "GET", "/records?limit=2")
        self.assertEqual(env["status"], 200)
        self.assertEqual(len(env["body"]["items"]), 2)
        self.assertEqual(env["body"]["total_records"], 3)
        self.assertEqual(env["body"]["dataset_source"], "customers.csv")

    def test_list_pagination_offset(self):
        env = _req(self.runtime, "GET", "/customers?limit=1&offset=1")
        self.assertEqual(env["status"], 200)
        self.assertEqual(len(env["body"]["items"]), 1)
        self.assertEqual(env["body"]["items"][0]["customer_id"], "c2")
        self.assertTrue(env["body"]["has_more"])

    def test_list_cursor_roundtrip(self):
        first = _req(self.runtime, "GET", "/customers?limit=2")["body"]
        self.assertIsNotNone(first["next_cursor"])
        second = _req(
            self.runtime, "GET", f"/customers?limit=2&cursor={first['next_cursor']}"
        )["body"]
        self.assertEqual(len(second["items"]), 1)
        self.assertEqual(second["items"][0]["customer_id"], "c3")
        self.assertIsNone(second["next_cursor"])

    def test_list_bad_cursor_422(self):
        env = _req(self.runtime, "GET", "/customers?cursor=!!!not-base64!!!")
        self.assertEqual(env["status"], 422)
        self.assertEqual(env["content_type"], "application/problem+json")
        self.assertEqual(env["body"]["invalid_params"][0]["name"], "cursor")

    def test_list_q_filter(self):
        env = _req(self.runtime, "GET", "/customers?q=alice")
        self.assertEqual(len(env["body"]["items"]), 1)
        self.assertEqual(env["body"]["items"][0]["name"], "Alice")

    def test_get_item(self):
        env = _req(self.runtime, "GET", "/customers/c2")
        self.assertEqual(env["status"], 200)
        self.assertEqual(env["body"]["name"], "Bob")
        # coerced types
        self.assertIsInstance(env["body"]["balance"], float)
        self.assertIs(env["body"]["is_active"], False)

    def test_get_item_404(self):
        env = _req(self.runtime, "GET", "/customers/nope")
        self.assertEqual(env["status"], 404)
        self.assertEqual(env["content_type"], "application/problem+json")

    def test_post_create(self):
        env = _req(
            self.runtime, "POST", "/customers",
            json.dumps({"name": "Dave", "balance": "75.25", "is_active": True, "plan_tier": "pro"}),
        )
        self.assertEqual(env["status"], 201)
        self.assertEqual(env["body"]["name"], "Dave")
        self.assertTrue(env["body"]["customer_id"])
        self.assertIsInstance(env["body"]["balance"], float)

    def test_post_malformed_json(self):
        env = _req(self.runtime, "POST", "/customers", "{not json")
        self.assertEqual(env["status"], 422)

    def test_patch_item(self):
        env = _req(self.runtime, "PATCH", "/customers/c1", json.dumps({"plan_tier": "enterprise"}))
        self.assertEqual(env["status"], 200)
        self.assertEqual(env["body"]["plan_tier"], "enterprise")
        self.assertEqual(env["body"]["name"], "Alice")

    def test_patch_404(self):
        env = _req(self.runtime, "PATCH", "/customers/ghost", json.dumps({"name": "X"}))
        self.assertEqual(env["status"], 404)

    def test_delete_item(self):
        env = _req(self.runtime, "DELETE", "/customers/c3")
        self.assertEqual(env["status"], 204)
        env = _req(self.runtime, "GET", "/customers/c3")
        self.assertEqual(env["status"], 404)

    def test_analytics_summary(self):
        env = _req(self.runtime, "GET", "/customers/analytics/summary")
        self.assertEqual(env["status"], 200)
        metrics = env["body"]["metrics"]
        self.assertEqual(metrics["total_records"], 3)
        self.assertEqual(metrics["avg_balance"], 116.83)
        self.assertEqual(metrics["plan_distribution"]["pro"], 1)

    def test_unknown_route_404(self):
        env = _req(self.runtime, "GET", "/nope")
        self.assertEqual(env["status"], 404)
        self.assertIn("route-not-found", env["body"]["type"])

    def test_unconfigured_runtime_500(self):
        runtime = _load_runtime()
        env = _req(runtime, "GET", "/healthz")
        self.assertEqual(env["status"], 500)

    def test_studio_html_wires_wasm_runtime(self):
        html = (_RUNTIME_PATH.parent / "index.html").read_text(encoding="utf-8")
        self.assertIn("wasm_runtime.py", html)
        self.assertIn('id="btn-wasm-toggle"', html)
        self.assertIn("ensurePyodide", html)


if __name__ == "__main__":
    unittest.main()
