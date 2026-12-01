"""Tests for live MySQL/MariaDB introspection (`introspect_mysql`).

Unit tests run against a fake MySQLConnection so CI needs no server. A
live integration test runs only when DATAPI_MYSQL_TEST_URI is set.
"""

import os
import re
import unittest
from unittest import mock

import datapi.infer as infer
from datapi.infer import (
    introspect_mysql,
    is_mysql_uri,
    parse_mysql_uri,
)
from datapi.mysqlwire import MySQLError


class ParseMysqlUriTests(unittest.TestCase):
    def test_basic_uri(self):
        info = parse_mysql_uri("mysql://alice:s3cret@db.example.com:3307/shop")
        self.assertEqual(info["host"], "db.example.com")
        self.assertEqual(info["port"], 3307)
        self.assertEqual(info["user"], "alice")
        self.assertEqual(info["password"], "s3cret")
        self.assertEqual(info["database"], "shop")
        self.assertEqual(info["socket_path"], "")

    def test_mariadb_scheme_and_defaults(self):
        info = parse_mysql_uri("mariadb://h/")
        self.assertEqual(info["port"], 3306)
        self.assertEqual(info["database"], "")

    def test_socket_param(self):
        info = parse_mysql_uri("mysql://root@localhost/shop?socket=/tmp/mysql.sock")
        self.assertEqual(info["socket_path"], "/tmp/mysql.sock")

    def test_socket_dir_host(self):
        info = parse_mysql_uri("mysql:///shop?host=/tmp/mysql.sock")
        self.assertEqual(info["host"], "localhost")
        self.assertEqual(info["socket_path"], "/tmp/mysql.sock")

    def test_bad_scheme_and_port_rejected(self):
        with self.assertRaises(ValueError):
            parse_mysql_uri("postgresql://h/d")
        with self.assertRaises(ValueError):
            parse_mysql_uri("mysql://h:notaport/d")


class IsMysqlUriTests(unittest.TestCase):
    def test_detection(self):
        self.assertTrue(is_mysql_uri("mysql://h/d"))
        self.assertTrue(is_mysql_uri("MARIADB://h/d"))
        self.assertFalse(is_mysql_uri("postgresql://h/d"))
        self.assertFalse(is_mysql_uri("data.csv"))


class FakeMySQLConnection:
    """Scripted stand-in for MySQLConnection; dispatches on SQL content."""

    instances = []

    TABLES = ["authors", "books", "logs"]
    COLUMNS = {
        "authors": [
            ("id", "int", "int(11)", "NO"),
            ("name", "varchar", "varchar(255)", "NO"),
            ("country", "varchar", "varchar(8)", "YES"),
        ],
        "books": [
            ("id", "bigint", "bigint(20)", "NO"),
            ("title", "text", "text", "NO"),
            ("author_id", "int", "int(11)", "NO"),
            ("price", "decimal", "decimal(10,2)", "YES"),
            ("published_on", "date", "date", "NO"),
            ("in_print", "tinyint", "tinyint(1)", "NO"),
        ],
        "logs": [("id", "int", "int(11)", "NO"), ("msg", "text", "text", "YES")],
    }
    PKS = {"authors": [("id",)], "books": [("id",)], "logs": [("id",)]}
    FKS = {"books": [("author_id", "authors", "id")]}
    COUNTS = {"authors": 2, "books": 1, "logs": 0}
    SAMPLES = {
        "authors": (
            ["id", "name", "country"],
            [["1", "Alice", "US"], ["2", "Bob", None]],
        ),
        "books": (
            ["id", "title", "author_id", "price", "published_on", "in_print"],
            [["10", "Dune", "1", "12.50", "1965-01-01", "1"]],
        ),
        "logs": ([], []),
    }

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        FakeMySQLConnection.instances.append(self)

    def connect(self):
        pass

    def close(self):
        self.closed = True

    def query(self, sql):
        if "information_schema.TABLES" in sql:
            return [], [[t] for t in self.TABLES]
        table = self._table_of(sql)
        if "information_schema.COLUMNS" in sql:
            return [], [list(r) for r in self.COLUMNS[table]]
        if "CONSTRAINT_NAME = 'PRIMARY'" in sql:
            return [], [list(r) for r in self.PKS.get(table, [])]
        if "REFERENCED_TABLE_NAME IS NOT NULL" in sql:
            return [], [list(r) for r in self.FKS.get(table, [])]
        if "COUNT(*)" in sql:
            return [], [[str(self.COUNTS[table])]]
        if sql.strip().startswith("SELECT *"):
            cols, rows = self.SAMPLES[table]
            return list(cols), [list(r) for r in rows]
        raise AssertionError(f"unexpected query: {sql}")

    @staticmethod
    def _table_of(sql):
        m = re.search(r"TABLE_NAME = '([^']+)'", sql) or re.search(
            r"`\w+`\.`(\w+)`", sql
        )
        if not m:
            raise AssertionError(f"no table in query: {sql}")
        return m.group(1)


class IntrospectMysqlTests(unittest.TestCase):
    def setUp(self):
        FakeMySQLConnection.instances = []
        patcher = mock.patch.object(infer, "MySQLConnection", FakeMySQLConnection)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_introspects_tables_constraints_and_types(self):
        schemas = {s.resource_name: s for s in introspect_mysql("mysql://h/shop")}
        self.assertEqual(set(schemas), {"author", "book", "log"})

        authors = schemas["author"]
        self.assertEqual(authors.primary_key, "id")
        self.assertEqual(authors.row_count, 2)
        by_name = {f.name: f for f in authors.fields}
        self.assertFalse(by_name["name"].nullable)
        self.assertTrue(by_name["country"].nullable)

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
        introspect_mysql(
            "mysql://alice:p%40ss@db.example.com:3307/shop?socket=%2Ftmp%2Fs.sock"
        )
        conn = FakeMySQLConnection.instances[0]
        self.assertEqual(conn.kwargs["host"], "db.example.com")
        self.assertEqual(conn.kwargs["port"], 3307)
        self.assertEqual(conn.kwargs["user"], "alice")
        self.assertEqual(conn.kwargs["password"], "p@ss")
        self.assertEqual(conn.kwargs["database"], "shop")
        self.assertEqual(conn.kwargs["socket_path"], "/tmp/s.sock")
        self.assertTrue(conn.closed)

    def test_missing_database_rejected(self):
        with self.assertRaises(ValueError):
            introspect_mysql("mysql://h/")

    def test_mysql_errors_surface_as_value_error(self):
        class Failing(FakeMySQLConnection):
            def connect(self):
                raise MySQLError("access denied")

        with mock.patch.object(infer, "MySQLConnection", Failing):
            with self.assertRaises(ValueError):
                introspect_mysql("mysql://h/shop")

    def test_empty_database_raises(self):
        class Empty(FakeMySQLConnection):
            TABLES = []

        with mock.patch.object(infer, "MySQLConnection", Empty):
            with self.assertRaises(ValueError):
                introspect_mysql("mysql://h/shop")


@unittest.skipUnless(
    os.environ.get("DATAPI_MYSQL_TEST_URI"), "set DATAPI_MYSQL_TEST_URI for live MySQL test"
)
class LiveMysqlTests(unittest.TestCase):
    def test_live_introspection(self):
        schemas = introspect_mysql(os.environ["DATAPI_MYSQL_TEST_URI"])
        self.assertTrue(schemas)
        for s in schemas:
            self.assertTrue(s.fields)


if __name__ == "__main__":
    unittest.main()
