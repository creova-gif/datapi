"""
Subresource route tests for generated Datapi apps.
Covers GET /{parents}/{id}/{children} emission from inferred foreign keys:
route presence, 404 on missing parent, FK-filtered results, pagination shape,
and auth enforcement when --auth is enabled.
"""

import ast
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from datapi.generator import generate_project
from datapi.infer import (
    ForeignKeyDef,
    infer_from_directory,
    infer_multi_table_relationships,
    infer_schema_from_records,
)
from datapi.planner import create_api_plan


class TestSubresourceRoutes(unittest.TestCase):
    def _make_fixture_dir(self, tmpdir):
        p = Path(tmpdir)
        (p / "customers.csv").write_text(
            "customer_id,name,email\n"
            "1,Alice,alice@example.com\n"
            "2,Bob,bob@example.com\n"
        )
        (p / "orders.csv").write_text(
            "order_id,customer_id,total,status\n"
            "1001,1,49.99,pending\n"
            "1002,2,19.99,completed\n"
            "1003,1,99.50,completed\n"
        )
        return p

    def _load_app(self, plan, tmpdir):
        files = generate_project(plan, Path(tmpdir) / "gen")
        code = Path(files["app/main.py"]).read_text(encoding="utf-8")
        ast.parse(code)
        mod = {}
        exec(compile(code, "app_main_test", "exec"), mod)
        return mod["app"], code

    def test_subresource_route_emitted_and_filters_by_fk(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            schemas = infer_from_directory(self._make_fixture_dir(tmpdir))
            plan = create_api_plan(schemas, auth_enabled=False)
            app, code = self._load_app(plan, tmpdir)
            client = TestClient(app)

            self.assertIn('/customers/{customer_id}/orders', code)

            res = client.get("/customers/1/orders")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertEqual(body["total"], 2)
            self.assertEqual(
                sorted(o["order_id"] for o in body["items"]),
                [1001, 1003],
            )
            self.assertIn("pagination", body)
            self.assertEqual(body["pagination"]["total"], 2)

    def test_writes_reject_unknown_parent(self):
        for backend in ("memory", "sqlite"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmpdir:
                os.environ["DATABASE_PATH"] = str(Path(tmpdir) / "data.db")
                schemas = infer_from_directory(self._make_fixture_dir(tmpdir))
                plan = create_api_plan(schemas, auth_enabled=False, db_backend=backend)
                app, _ = self._load_app(plan, tmpdir)
                client = TestClient(app)
                order = {"customer_id": 999, "total": 5.0, "status": "pending"}

                res = client.post("/orders", json=order)
                self.assertEqual(res.status_code, 422)
                self.assertEqual(res.headers["content-type"], "application/problem+json")
                self.assertEqual(client.get("/orders").json()["total"], 3)

                res = client.patch("/orders/1001", json={"customer_id": 999})
                self.assertEqual(res.status_code, 422)
                self.assertEqual(client.get("/orders/1001").json()["customer_id"], 1)

                res = client.post("/orders", json={**order, "customer_id": 2})
                self.assertEqual(res.status_code, 201)
                self.assertEqual(client.patch("/orders/1002", json={"customer_id": 1}).status_code, 200)
                self.assertEqual(client.patch("/orders/1002", json={"status": "shipped"}).status_code, 200)

    def test_declared_fk_wins_over_name_based_guess(self):
        accounts = infer_schema_from_records([{"id": 7, "name": "Acme"}], resource_name="account")
        customers = infer_schema_from_records([{"customer_id": 1, "name": "Alice"}], resource_name="customer")
        orders = infer_schema_from_records([{"order_id": 1, "customer_id": 7, "total": 5.0}], resource_name="order")
        orders.foreign_keys.append(ForeignKeyDef(field_name="customer_id", target_resource="account", target_field="id"))
        infer_multi_table_relationships([accounts, customers, orders])
        self.assertEqual(len(orders.foreign_keys), 2)
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = create_api_plan([orders, accounts, customers], auth_enabled=False)
            client = TestClient(self._load_app(plan, tmpdir)[0])
            self.assertEqual(client.post("/orders", json={"customer_id": 7, "total": 1.0}).status_code, 201)
            self.assertEqual(client.post("/orders", json={"customer_id": 1, "total": 1.0}).status_code, 422)

    def test_implicit_pk_reference_uses_parent_primary_key(self):
        customers = infer_schema_from_records([{"customer_id": 1, "name": "Alice"}], resource_name="customer")
        orders = infer_schema_from_records([{"order_id": 1, "customer_id": 1, "total": 5.0}], resource_name="order")
        orders.foreign_keys.append(ForeignKeyDef(field_name="customer_id", target_resource="customer", target_field="id"))
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = create_api_plan([orders, customers], auth_enabled=False)
            client = TestClient(self._load_app(plan, tmpdir)[0])
            self.assertEqual(client.post("/orders", json={"customer_id": 1, "total": 1.0}).status_code, 201)
            self.assertEqual(client.post("/orders", json={"customer_id": 999, "total": 1.0}).status_code, 422)

    def test_unknown_target_column_is_not_checked_against_primary_key(self):
        customers = infer_schema_from_records([{"customer_id": 1, "name": "Alice"}], resource_name="customer")
        orders = infer_schema_from_records([{"order_id": 1, "customer_ref": "x", "total": 5.0}], resource_name="order")
        orders.foreign_keys.append(ForeignKeyDef(field_name="customer_ref", target_resource="customer", target_field="legacy_code"))
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = create_api_plan([orders, customers], auth_enabled=False)
            app, code = self._load_app(plan, tmpdir)
            self.assertNotIn("_check_order_references", code)
            self.assertEqual(TestClient(app).post("/orders", json={"customer_ref": "1", "total": 1.0}).status_code, 201)

    def test_subresource_404_for_missing_parent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            schemas = infer_from_directory(self._make_fixture_dir(tmpdir))
            plan = create_api_plan(schemas, auth_enabled=False)
            app, _ = self._load_app(plan, tmpdir)
            client = TestClient(app)

            res = client.get("/customers/999/orders")
            self.assertEqual(res.status_code, 404)

    def test_subresource_empty_children(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = self._make_fixture_dir(tmpdir)
            (p / "customers.csv").write_text(
                "customer_id,name,email\n9,Solo,solo@example.com\n"
            )
            schemas = infer_from_directory(p)
            plan = create_api_plan(schemas, auth_enabled=False)
            app, _ = self._load_app(plan, tmpdir)
            client = TestClient(app)

            res = client.get("/customers/9/orders")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["total"], 0)
            self.assertEqual(res.json()["items"], [])

    def test_subresource_enforces_auth_when_enabled(self):
        import os

        prev = os.environ.get("API_KEY")
        os.environ["API_KEY"] = "test-key"
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                schemas = infer_from_directory(self._make_fixture_dir(tmpdir))
                plan = create_api_plan(schemas, auth_enabled=True)
                app, code = self._load_app(plan, tmpdir)
                client = TestClient(app)

                self.assertIn('Depends(require_scope("read"))', code)
                res = client.get("/customers/1/orders")
                self.assertEqual(res.status_code, 401)
                res = client.get("/customers/1/orders", headers={"X-API-Key": "test-key"})
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["total"], 2)
        finally:
            if prev is None:
                os.environ.pop("API_KEY", None)
            else:
                os.environ["API_KEY"] = prev

    def test_no_subresource_routes_without_fks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir)
            (p / "widgets.csv").write_text("id,name\n1,a\n")
            (p / "gadgets.csv").write_text("id,label\n1,b\n")
            schemas = infer_from_directory(p)
            plan = create_api_plan(schemas, auth_enabled=False)
            _, code = self._load_app(plan, tmpdir)
            self.assertNotIn("_for_", code)


if __name__ == "__main__":
    unittest.main()
