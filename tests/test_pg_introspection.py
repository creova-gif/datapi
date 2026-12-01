"""Tests for live PostgreSQL introspection (`introspect_postgres`).

Unit tests run against a fake PGConnection so CI needs no server. A live
integration test runs only when DATAPI_PG_TEST_URI is set.
"""

import os
import re
import unittest
from unittest import mock

import datapi.infer as infer
from datapi.infer import (
    introspect_postgres,
    is_postgres_uri,
    parse_postgres_uri,
)
from datapi.pgwire import PGError


class ParsePostgresUriTests(unittest.TestCase):
    def test_basic_uri(self):
        info = parse_postgres_uri("postgresql://alice:s3cret@db.example.com:5433/shop")
        self.assertEqual(info["host"], "db.example.com")
        self.assertEqual(info["port"], 5433)
        self.assertEqual(info["user"], "alice")
        self.assertEqual(info["password"], "s3cret")
        self.assertEqual(info["database"], "shop")
        self.assertEqual(info["sslmode"], "prefer")

    def test_defaults(self):
        info = parse_postgres_uri("postgres://h/")
        self.assertEqual(info["port"], 5432)
        self.assertEqual(info["database"], info["user"])
        self.assertEqual(info["sslmode"], "prefer")

    def test_query_params_and_socket_dir(self):
        info = parse_postgres_uri(
            "postgresql:///shop?host=/var/run/postgresql&port=55432"
            "&user=postgres&sslmode=disable"
        )
        self.assertEqual(info["host"], "/var/run/postgresql")
        self.assertEqual(info["port"], 55432)
        self.assertEqual(info["user"], "postgres")
        self.assertEqual(info["sslmode"], "disable")

    def test_encoded_socket_host(self):
        info = parse_postgres_uri("postgresql://%2Ftmp/db")
        self.assertEqual(info["host"], "/tmp")

    def test_sslmode_aliases(self):
        self.assertEqual(
            parse_postgres_uri("postgresql://h/d?sslmode=verify-full")["sslmode"],
            "require",
        )
        self.assertEqual(
            parse_postgres_uri("postgresql://h/d?sslmode=allow")["sslmode"],
            "prefer",
        )

    def test_bad_scheme_and_sslmode_rejected(self):
        with self.assertRaises(ValueError):
            parse_postgres_uri("mysql://h/d")
        with self.assertRaises(ValueError):
            parse_postgres_uri("postgresql://h/d?sslmode=bogus")


class IsPostgresUriTests(unittest.TestCase):
    def test_detection(self):
        self.assertTrue(is_postgres_uri("postgresql://h/d"))
        self.assertTrue(is_postgres_uri("POSTGRES://h/d"))
        self.assertFalse(is_postgres_uri("sqlite:///x.db"))
        self.assertFalse(is_postgres_uri("data.csv"))


class FakePGConnection:
    """Scripted stand-in for PGConnection; dispatches on SQL content."""

    instances = []

    TABLES = [("public", "authors"), ("public", "books"), ("public", "logs")]
    COLUMNS = {
        "authors": [
            ("id", "integer", "NO"),
            ("name", "character varying", "NO"),
            ("country", "character varying", "YES"),
        ],
        "books": [
            ("id", "bigint", "NO"),
            ("title", "text", "NO"),
            ("author_id", "integer", "NO"),
            ("price", "numeric", "YES"),
            ("published_on", "date", "NO"),
            ("in_print", "boolean", "NO"),
        ],
        "logs": [("id", "integer", "NO"), ("msg", "text", "YES")],
    }
    PKS = {"authors": [("id",)], "books": [("id",)], "logs": [("id",)]}
    FKS = {
        "books": [("author_id", "public", "authors", "id")],
    }
    COUNTS = {"authors": 2, "books": 1, "logs": 0}
    SAMPLES = {
        "authors": (
            ["id", "name", "country"],
            [["1", "Alice", "US"], ["2", "Bob", None]],
        ),
        "books": (
            ["id", "title", "author_id", "price", "published_on", "in_print"],
            [["10", "Dune", "1", "12.50", "1965-01-01", "t"]],
        ),
        "logs": ([], []),
    }

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        FakePGConnection.instances.append(self)

    def connect(self):
        pass

    def close(self):
        self.closed = True

    def query(self, sql):
        if "information_schema.tables" in sql:
            return [], list(self.TABLES)
        table = self._table_of(sql)
        if "information_schema.columns" in sql:
            return [], [list(r) for r in self.COLUMNS[table]]
        if "PRIMARY KEY" in sql:
            return [], [list(r) for r in self.PKS.get(table, [])]
        if "FOREIGN KEY" in sql:
            return [], [list(r) for r in self.FKS.get(table, [])]
        if "COUNT(*)" in sql:
            return [], [[str(self.COUNTS[table])]]
        if sql.strip().startswith("SELECT *"):
            cols, rows = self.SAMPLES[table]
            return list(cols), [list(r) for r in rows]
        raise AssertionError(f"unexpected query: {sql}")

    @staticmethod
    def _table_of(sql):
        m = re.search(r"table_name = '([^']+)'", sql) or re.search(
            r'"\w+"\."(\w+)"', sql
        )
        if not m:
            raise AssertionError(f"no table in query: {sql}")
        return m.group(1)


class IntrospectPostgresTests(unittest.TestCase):
    def setUp(self):
        FakePGConnection.instances = []
        patcher = mock.patch.object(infer, "PGConnection", FakePGConnection)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_introspects_tables_constraints_and_types(self):
        schemas = {s.resource_name: s for s in introspect_postgres("postgresql://h/shop")}
        self.assertEqual(set(schemas), {"author", "book", "log"})

        authors = schemas["author"]
        self.assertEqual(authors.primary_key, "id")
        self.assertEqual(authors.row_count, 2)
        by_name = {f.name: f for f in authors.fields}
        self.assertFalse(by_name["name"].nullable)
        self.assertTrue(by_name["country"].nullable)
        self.assertEqual(by_name["id"].python_type, "int")

        books = schemas["book"]
        self.assertEqual(books.row_count, 1)
        book_fields = {f.name: f for f in books.fields}
        self.assertEqual(book_fields["price"].openapi_type, "number")
        self.assertEqual(book_fields["published_on"].openapi_format, "date")
        self.assertEqual(book_fields["in_print"].python_type, "bool")
        self.assertTrue(
            any(
                fk.field_name == "author_id"
                and fk.target_resource == "author"
                and fk.target_field == "id"
                for fk in books.foreign_keys
            )
        )

        logs = schemas["log"]
        self.assertEqual(logs.row_count, 0)
        self.assertEqual(logs.primary_key, "id")
        self.assertEqual([f.name for f in logs.fields], ["id", "msg"])

    def test_connection_kwargs_passed_through(self):
        introspect_postgres(
            "postgresql://alice:p%40ss@db.example.com:5444/shop?sslmode=disable"
        )
        conn = FakePGConnection.instances[0]
        self.assertEqual(conn.kwargs["host"], "db.example.com")
        self.assertEqual(conn.kwargs["port"], 5444)
        self.assertEqual(conn.kwargs["user"], "alice")
        self.assertEqual(conn.kwargs["password"], "p@ss")
        self.assertEqual(conn.kwargs["database"], "shop")
        self.assertEqual(conn.kwargs["sslmode"], "disable")
        self.assertTrue(conn.closed)

    def test_pg_errors_surface_as_value_error(self):
        class Failing(FakePGConnection):
            def connect(self):
                raise PGError("password authentication failed")

        with mock.patch.object(infer, "PGConnection", Failing):
            with self.assertRaises(ValueError):
                introspect_postgres("postgresql://h/d")

    def test_empty_database_raises(self):
        class Empty(FakePGConnection):
            TABLES = []

        with mock.patch.object(infer, "PGConnection", Empty):
            with self.assertRaises(ValueError):
                introspect_postgres("postgresql://h/d")


@unittest.skipUnless(
    os.environ.get("DATAPI_PG_TEST_URI"), "set DATAPI_PG_TEST_URI for live PG test"
)
class LivePostgresTests(unittest.TestCase):
    def test_live_introspection(self):
        schemas = introspect_postgres(os.environ["DATAPI_PG_TEST_URI"])
        self.assertTrue(schemas)
        for s in schemas:
            self.assertTrue(s.fields)


if __name__ == "__main__":
    unittest.main()
