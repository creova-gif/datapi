"""
PostgreSQL storage backend tests for generated Datapi apps.

Covers --db postgres codegen: dict-compatible PostgresStore over the vendored
stdlib wire client, seeded persistence, CRUD parity with the in-memory
backend, and identifier safety invariants. A stateful FakePGConnection
implements just enough of the extended query protocol surface (execute()
returning column names, rows, and command tags) to exercise the store
without a live server.
"""

import ast
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from datapi.infer import infer_schema_from_records
from datapi.planner import create_api_plan
from datapi.generator import generate_project


class FakePGConnection:
    """In-memory stand-in for app.pgwire.PGConnection.

    Parses the fixed-shape SQL PostgresStore emits: CREATE TABLE (learns the
    column list and PRIMARY KEY), INSERT ... VALUES ... ON CONFLICT,
    INSERT ... SELECT ... RETURNING (insert_auto), SELECT */pk/COUNT,
    and DELETE. Rows are stored already-encoded, mirroring what the store
    sends as bind parameters.
    """

    databases = {}
    instances = []

    def __init__(self, dsn="fake"):
        self.dsn = dsn
        self.connected = False
        self.closed = False
        FakePGConnection.instances.append(self)

    @classmethod
    def from_uri(cls, uri, connect_timeout=10):
        return cls(dsn=uri)

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    def _db(self):
        return FakePGConnection.databases.setdefault(self.dsn, {})

    @staticmethod
    def _table_info(db, table):
        info = db.get(table)
        if info is None:
            info = {"cols": [], "pk": None, "rows": {}}
            db[table] = info
        return info

    def execute(self, sql, params=None):
        params = list(params or [])
        s = " ".join(sql.split())

        m = re.match(
            r'CREATE TABLE IF NOT EXISTS "(\w+)" \((.*)\)\s*$', s
        )
        if m:
            table, defs = m.group(1), m.group(2)
            info = self._table_info(self._db(), table)
            for part in defs.split(", "):
                cm = re.match(r'"?(\w+)"? (.+)', part.strip())
                if not cm:
                    continue
                name, decl = cm.group(1), cm.group(2)
                if name not in info["cols"]:
                    info["cols"].append(name)
                if "PRIMARY KEY" in decl:
                    info["pk"] = name
            return [], [], "CREATE TABLE"

        m = re.match(r'INSERT INTO "(\w+)" \(([^)]*)\) SELECT (.*) RETURNING "(\w+)"', s)
        if m:
            table, col_list, _, ret_col = m.groups()
            info = self._table_info(self._db(), table)
            col_names = re.findall(r'"?(\w+)"?', col_list)
            non_pk = [c for c in col_names if c != info["pk"]]
            vals = {c: p for c, p in zip(non_pk, params)}
            pk_vals = list(info["rows"].keys())
            vals[info["pk"]] = (max(pk_vals) + 1) if pk_vals else 1
            info["rows"][vals[info["pk"]]] = vals
            return [ret_col], [[vals[ret_col]]], "INSERT 0 1"

        m = re.match(r'INSERT INTO "(\w+)" \(([^)]*)\) VALUES \(([^)]*)\)(.*)', s)
        if m:
            table, col_list, _, rest = m.groups()
            info = self._table_info(self._db(), table)
            col_names = re.findall(r'"?(\w+)"?', col_list)
            row = dict(zip(col_names, params))
            pk_val = row.get(info["pk"])
            if "DO UPDATE" in rest:
                info["rows"][pk_val] = row
            else:
                info["rows"].setdefault(pk_val, row)
            return [], [], "INSERT 0 1"

        m = re.match(r'DELETE FROM "(\w+)" WHERE "(\w+)" = \$1', s)
        if m:
            table, pk_col = m.groups()
            info = self._table_info(self._db(), table)
            removed = info["rows"].pop(params[0], None)
            return [], [], f"DELETE {1 if removed is not None else 0}"

        m = re.match(r'SELECT 1 FROM "(\w+)" WHERE name = \$1', s)
        if m:
            info = self._table_info(self._db(), m.group(1))
            hit = params[0] in info["rows"]
            return ["?column?"], ([[1]] if hit else []), "SELECT 1"

        m = re.match(r'SELECT COUNT\(\*\) AS n FROM "(\w+)"', s)
        if m:
            info = self._table_info(self._db(), m.group(1))
            return ["n"], [[len(info["rows"])]], f"SELECT {len(info['rows'])}"

        m = re.match(r'SELECT "(\w+)" FROM "(\w+)"', s)
        if m:
            sel_col, table = m.groups()
            info = self._table_info(self._db(), table)
            rows = [[info["rows"][k].get(sel_col, k) if isinstance(info["rows"][k], dict) else k] for k in info["rows"]]
            return [sel_col], rows, f"SELECT {len(rows)}"

        m = re.match(r'SELECT \* FROM "(\w+)" WHERE "(\w+)" = \$1', s)
        if m:
            table, pk_col = m.groups()
            info = self._table_info(self._db(), table)
            row = info["rows"].get(params[0])
            cols = info["cols"] or list(row.keys()) if row else info["cols"]
            out = [[row[c] for c in cols]] if row else []
            return cols, out, f"SELECT {len(out)}"

        m = re.match(r'SELECT \* FROM "(\w+)"', s)
        if m:
            info = self._table_info(self._db(), m.group(1))
            cols = info["cols"]
            rows = [[r[c] for c in cols] for r in info["rows"].values()]
            return cols, rows, f"SELECT {len(rows)}"

        raise AssertionError(f"unexpected query: {sql}")


class TestPostgresStorage(unittest.TestCase):
    def setUp(self):
        self.sample_records = [
            {"id": 1, "title": "Widget Alpha", "price": 19.99, "in_stock": True},
            {"id": 2, "title": "Widget Beta", "price": 29.99, "in_stock": False},
            {"id": 3, "title": "Widget Gamma", "price": 39.99, "in_stock": True},
        ]
        self.schema = infer_schema_from_records(self.sample_records, resource_name="widget")
        FakePGConnection.databases = {}
        FakePGConnection.instances = []
        self._prev_dsn = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = "postgresql://fake/db"

    def tearDown(self):
        if self._prev_dsn is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._prev_dsn

    def _generate_and_load_app(self, plan):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        files = generate_project(plan, Path(tmpdir))
        sys.path.insert(0, tmpdir)
        self.addCleanup(sys.path.remove, tmpdir)
        for mod in ("app.main", "app.pgwire", "app"):
            sys.modules.pop(mod, None)
        import app.pgwire

        app.pgwire.PGConnection = FakePGConnection
        import app.main

        return app.main, files

    def _generate_code(self, plan):
        with tempfile.TemporaryDirectory() as tmpdir:
            files = generate_project(plan, Path(tmpdir))
            code = Path(files["app/main.py"]).read_text(encoding="utf-8")
            pgwire_path = files.get("app/pgwire.py")
            pgwire = (
                Path(pgwire_path).read_text(encoding="utf-8")
                if pgwire_path
                else ""
            )
        ast.parse(code)
        if pgwire:
            ast.parse(pgwire)
        return code, files

    def test_memory_backend_unchanged(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="memory")
        code, _ = self._generate_code(plan)
        self.assertIn("db: Dict[str, Dict[str, Any]]", code)
        self.assertNotIn("PostgresStore", code)
        self.assertNotIn("DATABASE_URL", code)

    def test_postgres_backend_emits_store_and_pgwire(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        code, files = self._generate_code(plan)
        self.assertIn("class PostgresStore(MutableMapping)", code)
        self.assertIn("from app.pgwire import PGConnection", code)
        self.assertIn("DATABASE_URL", code)
        self.assertIn("_SAFE_IDENT_RE", code)
        self.assertNotIn("db: Dict[str, Dict[str, Any]] = {}", code)
        self.assertIn("app/pgwire.py", files)
        with tempfile.TemporaryDirectory() as tmpdir:
            generate_project(plan, Path(tmpdir))
            test_code = Path(tmpdir, "tests", "test_api.py").read_text(encoding="utf-8")
        self.assertIn("test_postgres_backend_uses_pgwire_store", test_code)

    def test_postgres_crud_parity(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        main, _ = self._generate_and_load_app(plan)
        client = TestClient(main.app)

        res = client.get("/widgets")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["total"], 3)
        self.assertEqual(client.get("/healthz").json()["records_count"], 3)

        res = client.post(
            "/widgets",
            json={"title": "Widget Zeta", "price": 9.99, "in_stock": True},
        )
        self.assertEqual(res.status_code, 201)
        new_id = res.json()["id"]
        self.assertEqual(int(new_id), 4)

        self.assertEqual(client.get(f"/widgets/{new_id}").json()["title"], "Widget Zeta")
        res = client.patch(f"/widgets/{new_id}", json={"price": 4.99})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(float(res.json()["price"]), 4.99)
        self.assertEqual(client.delete(f"/widgets/{new_id}").status_code, 204)
        self.assertEqual(client.get(f"/widgets/{new_id}").status_code, 404)

    def test_postgres_seed_runs_once(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        main, _ = self._generate_and_load_app(plan)
        client = TestClient(main.app)
        self.assertEqual(client.delete("/widgets/1").status_code, 204)

        for mod in ("app.main", "app.pgwire", "app"):
            sys.modules.pop(mod, None)
        import app.pgwire

        app.pgwire.PGConnection = FakePGConnection
        import app.main as main2

        client2 = TestClient(main2.app)
        self.assertEqual(client2.get("/widgets/1").status_code, 404)
        self.assertEqual(client2.get("/widgets").json()["total"], 2)

    def test_postgres_types_round_trip(self):
        schema = infer_schema_from_records(
            [{"id": 1, "unit_price": 12.34, "is_active": True, "name": "gadget"}],
            resource_name="gadget",
        )
        plan = create_api_plan(schema, auth_enabled=False, db_backend="postgres")
        main, _ = self._generate_and_load_app(plan)
        data = TestClient(main.app).get("/gadgets/1").json()
        self.assertEqual(data["is_active"], True)
        self.assertEqual(float(data["unit_price"]), 12.34)

    def test_postgres_string_seed_values_coerce(self):
        schema = infer_schema_from_records(
            [{"id": "1", "name": "a", "in_stock": "false"}],
            resource_name="thing",
        )
        plan = create_api_plan(schema, auth_enabled=False, db_backend="postgres")
        main, _ = self._generate_and_load_app(plan)
        row = TestClient(main.app).get("/things/1").json()
        self.assertEqual(row["in_stock"], False)

    def test_postgres_invalid_pk_lookup_returns_404(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        main, _ = self._generate_and_load_app(plan)
        client = TestClient(main.app)
        self.assertEqual(client.get("/widgets/not-an-id").status_code, 404)
        self.assertEqual(client.delete("/widgets/not-an-id").status_code, 404)

    def test_postgres_missing_database_url_rejected(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        os.environ.pop("DATABASE_URL", None)
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        generate_project(plan, Path(tmpdir))
        sys.path.insert(0, tmpdir)
        self.addCleanup(sys.path.remove, tmpdir)
        for mod in ("app.main", "app.pgwire", "app"):
            sys.modules.pop(mod, None)
        with self.assertRaises(RuntimeError):
            import app.main  # noqa: F401

    def test_terraform_includes_database_url_secret(self):
        plan = create_api_plan(self.schema, auth_enabled=False, db_backend="postgres")
        with tempfile.TemporaryDirectory() as tmpdir:
            generate_project(plan, Path(tmpdir))
            tf = Path(tmpdir, "terraform", "main.tf").read_text(encoding="utf-8")
        self.assertIn('variable "database_url"', tf)
        self.assertIn("sensitive   = true", tf)
        self.assertIn('name = "DATABASE_URL"', tf)


if __name__ == "__main__":
    unittest.main()
