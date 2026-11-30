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

            # Re-instantiating the app seeds idempotently (once-only marker)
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
        self.assertEqual(_sqlite_column_kind(fields[1]), "decimal")  # 'price' -> Decimal-safe TEXT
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

    def test_deleted_seed_record_does_not_resurrect(self):
        # Seeding must run once; deleted seed records must not come back
        # on app restart.
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            app, _ = self._generate_and_load_app(plan, db_path)
            client = TestClient(app)
            self.assertEqual(client.delete("/widgets/1").status_code, 204)

            app2, _ = self._generate_and_load_app(plan, db_path)
            client2 = TestClient(app2)
            self.assertEqual(client2.get("/widgets/1").status_code, 404)
            self.assertEqual(client2.get("/widgets").json()["total"], 2)

    def test_json_marker_literal_string_round_trip(self):
        # A literal string that begins with the internal JSON marker must
        # survive storage untouched instead of being parsed as a container.
        schema = infer_schema_from_records(
            [{"id": 1, "name": "x"}],
            resource_name="thing",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(schema, auth_enabled=False, db_backend="sqlite")
            app, code = self._generate_and_load_app(plan, db_path)
            mod = {}
            exec(compile(code, "app_main_test", "exec"), mod)
            store = mod["db"]
            store["10"] = {"id": 10, "name": "JSON:hello"}
            store["11"] = {"id": 11, "name": "\\path\\to"}
            store["12"] = {"id": 12, "name": "JSON:[1, 2]"}
            self.assertEqual(store["10"]["name"], "JSON:hello")
            self.assertEqual(store["11"]["name"], "\\path\\to")
            self.assertEqual(store["12"]["name"], "JSON:[1, 2]")
            # Real containers still decode through the marker.
            store["13"] = {"id": 13, "name": {"nested": True}}
            self.assertEqual(store["13"]["name"], {"nested": True})

    def test_invalid_pk_lookup_returns_404_not_500(self):
        # An int-PK lookup with a non-integer key must map to KeyError -> 404,
        # not an unhandled ValueError.
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            app, _ = self._generate_and_load_app(plan, db_path)
            client = TestClient(app)
            self.assertEqual(client.get("/widgets/not-an-id").status_code, 404)
            self.assertEqual(client.delete("/widgets/not-an-id").status_code, 404)

    def test_blank_cells_coerce_to_none(self):
        # Empty CSV cells in numeric/bool columns must store NULL, not crash
        # int('') / float('') conversion.
        schema = infer_schema_from_records(
            [{"id": 1, "price": 9.5, "qty": 3, "in_stock": True, "name": "a"}],
            resource_name="thing",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            plan = create_api_plan(schema, auth_enabled=False, db_backend="sqlite")
            app, code = self._generate_and_load_app(plan, db_path)
            mod = {}
            exec(compile(code, "app_main_test", "exec"), mod)
            store = mod["db"]
            store["9"] = {"id": 9, "price": "", "qty": "", "in_stock": "", "name": "b"}
            row = store["9"]
            self.assertIsNone(row["price"])
            self.assertIsNone(row["qty"])
            self.assertIsNone(row["in_stock"])

    def test_create_allocates_unique_int_ids(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            app, _ = self._generate_and_load_app(plan, db_path)
            client = TestClient(app)
            for title in ("D", "E"):
                res = client.post("/widgets", json={"title": title, "price": 1.0, "in_stock": True})
                self.assertEqual(res.status_code, 201)
            ids = {r["id"] for r in client.get("/widgets").json()["items"]}
            self.assertEqual(ids, {1, 2, 3, 4, 5})

    def test_values_and_items_decode_rows(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="sqlite")
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            app, code = self._generate_and_load_app(plan, db_path)
            mod = {}
            exec(compile(code, "app_main_test", "exec"), mod)
            store = mod["db"]
            vals = list(store.values())
            self.assertEqual(len(vals), 3)
            self.assertTrue(all(isinstance(v, dict) for v in vals))
            items = dict(store.items())
            self.assertEqual(items["1"]["title"], "Widget Alpha")
            self.assertIs(items["2"]["in_stock"], False)

    def test_invalid_backend_rejected(self):
        with self.assertRaises(ValueError):
            create_api_plan(self.schema, db_backend="postgres")


if __name__ == "__main__":
    unittest.main()
