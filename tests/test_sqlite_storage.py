"""
SQLite storage backend tests for generated Datapi apps.
Covers --db sqlite codegen: dict-compatible SQLiteStore, seeded persistence,
CRUD parity with the in-memory backend, and identifier safety invariants.
"""

import ast
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from datapi.infer import infer_schema_from_records
from datapi.planner import create_api_plan
from datapi.generator import generate_project, _sqlite_column_kind
from datapi.infer import FieldDef


class TestSQLiteStorage(unittest.TestCase):
    def setUp(self):
        self.sample_records = [
            {"id": 1, "title": "Widget Alpha", "price": 19.99, "in_stock": True},
            {"id": 2, "title": "Widget Beta", "price": 29.99, "in_stock": False},
            {"id": 3, "title": "Widget Gamma", "price": 39.99, "in_stock": True},
        ]
        self.schema = infer_schema_from_records(self.sample_records, resource_name="widget")
        self._prev_db_path = os.environ.get("DATABASE_PATH")

    def tearDown(self):
        if self._prev_db_path is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = self._prev_db_path

    def _generate_code(self, plan):
        with tempfile.TemporaryDirectory() as tmpdir:
            files = generate_project(plan, Path(tmpdir))
            code = Path(files["app/main.py"]).read_text(encoding="utf-8")
        ast.parse(code)
        return code

    def _generate_and_load_app(self, plan, db_path):
        os.environ["DATABASE_PATH"] = db_path
        code = self._generate_code(plan)
        mod = {}
        exec(compile(code, "app_main_test", "exec"), mod)
        return mod["app"], code

    def test_memory_backend_unchanged(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="memory")
        code = self._generate_code(plan)
        self.assertIn("db: Dict[str, Dict[str, Any]]", code)
        self.assertNotIn("SQLiteStore", code)
        self.assertNotIn("DATABASE_PATH", code)

    def test_sqlite_backend_emits_store(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
        code = self._generate_code(plan)
        self.assertIn("class SQLiteStore(MutableMapping)", code)
        self.assertIn("import sqlite3", code)
        self.assertIn("DATABASE_PATH", code)
        self.assertIn("_SAFE_IDENT_RE", code)
        # No dict-based store emitted for the primary resource
        self.assertNotIn("db: Dict[str, Dict[str, Any]] = {}", code)
        # Generated pytest suite gains the backend assertion
        with tempfile.TemporaryDirectory() as tmpdir:
            files = generate_project(plan, Path(tmpdir))
            test_code = Path(files["tests/test_api.py"]).read_text(encoding="utf-8")
        self.assertIn("test_sqlite_backend_persists_records", test_code)

    def test_sqlite_crud_parity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
            app, _ = self._generate_and_load_app(plan, db_path)
            client = TestClient(app)

            # Seed rows visible
            res = client.get("/widgets")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["total"], 3)

            # Health endpoint reports the store count
            self.assertEqual(client.get("/healthz").json()["records_count"], 3)

            # Create
            res = client.post("/widgets", json={"title": "Widget Zeta", "price": 9.99, "in_stock": True})
            self.assertEqual(res.status_code, 201)
            new_id = res.json()["id"]
            self.assertEqual(int(new_id), 4)

            # Row is on disk, not just in memory
            conn = sqlite3.connect(db_path)
            count = conn.execute('SELECT COUNT(*) FROM "widgets"').fetchone()[0]
            conn.close()
            self.assertEqual(count, 4)

            # Get / Patch / Delete
            self.assertEqual(client.get(f"/widgets/{new_id}").json()["title"], "Widget Zeta")
            res = client.patch(f"/widgets/{new_id}", json={"price": 4.99})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(float(res.json()["price"]), 4.99)
            self.assertEqual(client.delete(f"/widgets/{new_id}").status_code, 204)
            self.assertEqual(client.get(f"/widgets/{new_id}").status_code, 404)

    def test_sqlite_persistence_across_instances(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
            app, _ = self._generate_and_load_app(plan, db_path)
            client = TestClient(app)
            client.post("/widgets", json={"title": "Persisted", "price": 1.0, "in_stock": False})

            # A fresh connection sees seeds + created row without re-seeding dupes
            conn = sqlite3.connect(db_path)
            titles = [r[0] for r in conn.execute('SELECT "title" FROM "widgets" ORDER BY "id"').fetchall()]
            conn.close()
            self.assertEqual(titles, ["Widget Alpha", "Widget Beta", "Widget Gamma", "Persisted"])

            # Re-instantiating the app seeds idempotently (INSERT OR IGNORE)
            app2, _ = self._generate_and_load_app(plan, db_path)
            res = TestClient(app2).get("/widgets")
            self.assertEqual(res.json()["total"], 4)

    def test_bool_and_decimal_columns_round_trip(self):
        fields = [
            FieldDef(name="id", python_type="int", openapi_type="integer", is_primary_key=True),
            FieldDef(name="unit_price", python_type="float", openapi_type="number"),
            FieldDef(name="is_active", python_type="bool", openapi_type="boolean"),
            FieldDef(name="name", python_type="str", openapi_type="string"),
        ]
        self.assertEqual(_sqlite_column_kind(fields[0]), "int")
        self.assertEqual(_sqlite_column_kind(fields[1]), "str")  # 'price' -> Decimal-safe TEXT
        self.assertEqual(_sqlite_column_kind(fields[2]), "bool")
        self.assertEqual(_sqlite_column_kind(fields[3]), "str")

        schema = infer_schema_from_records(
            [{"id": 1, "unit_price": 12.34, "is_active": True, "name": "gadget"}],
            resource_name="gadget",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(schema, auth_enabled=False, db_backend="sqlite")
            app, _ = self._generate_and_load_app(plan, db_path)
            data = TestClient(app).get("/gadgets/1").json()
            self.assertEqual(data["is_active"], True)
            self.assertEqual(float(data["unit_price"]), 12.34)

    def test_string_seed_values_coerce_by_column_kind(self):
        # CSV-sourced seeds keep raw strings ('false', '1'); the store must
        # coerce them by column kind so reads match in-memory backend output.
        schema = infer_schema_from_records(
            [{"id": "1", "name": "a", "in_stock": "false"}],
            resource_name="thing",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(schema, auth_enabled=False, db_backend="sqlite")
            app, _ = self._generate_and_load_app(plan, db_path)
            row = TestClient(app).get("/things/1").json()
            self.assertEqual(row["in_stock"], False)
            self.assertEqual(row["id"], 1)

    def test_invalid_backend_rejected(self):
        with self.assertRaises(ValueError):
            create_api_plan(self.schema, db_backend="postgres")


if __name__ == "__main__":
    unittest.main()
