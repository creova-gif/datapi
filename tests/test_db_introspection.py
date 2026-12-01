"""Tests for live SQLite database introspection (`introspect_sqlite`)."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from datapi.infer import (
    infer_from_directory,
    introspect_sqlite,
    resolve_db_uri,
)


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE authors ("
        "id INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "country TEXT)"
    )
    cur.execute(
        "CREATE TABLE books ("
        "id INTEGER PRIMARY KEY, "
        "title TEXT NOT NULL, "
        "author_id INTEGER NOT NULL REFERENCES authors(id), "
        "price REAL, "
        "published_date TEXT)"
    )
    cur.execute("CREATE TABLE empty_log (ts TEXT, msg TEXT)")
    cur.executemany(
        "INSERT INTO authors (id, name, country) VALUES (?, ?, ?)",
        [(1, "Alice", "US"), (2, "Bob", None), (3, "Cid", "UK")],
    )
    cur.executemany(
        "INSERT INTO books (id, title, author_id, price, published_date) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "Dune", 1, 12.5, "1965-01-01"),
            (2, "Hyperion", 2, None, "1989-05-20"),
        ],
    )
    conn.commit()
    conn.close()


class ResolveDbUriTests(unittest.TestCase):
    def test_sqlite_uri_absolute(self):
        self.assertEqual(resolve_db_uri("sqlite:///tmp/x.db"), Path("/tmp/x.db"))

    def test_sqlite_uri_relative(self):
        self.assertEqual(resolve_db_uri("sqlite://data/x.db"), Path("data/x.db"))

    def test_plain_path_passthrough(self):
        self.assertEqual(resolve_db_uri("examples/customers.csv"), Path("examples/customers.csv"))

    def test_remote_schemes_rejected(self):
        for uri in ("mysql://h/db", "mariadb://h/db", "postgres:dbname"):
            with self.assertRaises(ValueError):
                resolve_db_uri(uri)

    def test_postgres_uri_returns_db_name(self):
        self.assertEqual(
            resolve_db_uri("postgresql://u:p@h:5432/shop"), Path("shop")
        )


class IntrospectSqliteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "shop.db"
        _make_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_tables_introspected_with_real_constraints(self):
        schemas = {s.resource_name: s for s in introspect_sqlite(self.db)}
        self.assertEqual(set(schemas), {"author", "book", "empty_log"})

        authors = schemas["author"]
        self.assertEqual(authors.primary_key, "id")
        self.assertEqual(authors.row_count, 3)
        by_name = {f.name: f for f in authors.fields}
        self.assertFalse(by_name["name"].nullable)   # declared NOT NULL
        self.assertTrue(by_name["country"].nullable)  # observed NULL

        books = schemas["book"]
        self.assertEqual(books.row_count, 2)
        self.assertTrue(
            any(
                fk.field_name == "author_id"
                and fk.target_resource == "author"
                and fk.target_field == "id"
                for fk in books.foreign_keys
            )
        )
        book_fields = {f.name: f for f in books.fields}
        self.assertEqual(book_fields["price"].openapi_type, "number")
        self.assertFalse(book_fields["author_id"].nullable)

    def test_empty_table_uses_declared_types(self):
        schemas = {s.resource_name: s for s in introspect_sqlite(self.db)}
        empty = schemas["empty_log"]
        self.assertEqual(empty.row_count, 0)
        self.assertEqual([f.name for f in empty.fields], ["ts", "msg"])
        self.assertTrue(all(f.openapi_type == "string" for f in empty.fields))

    def test_sqlite_uri_form_accepted(self):
        schemas = introspect_sqlite(f"sqlite://{self.db}")
        self.assertEqual(len(schemas), 3)

    def test_missing_db_raises(self):
        with self.assertRaises(FileNotFoundError):
            introspect_sqlite(Path(self.tmp.name) / "nope.db")

    def test_directory_mode_uses_full_introspection(self):
        schemas = {s.resource_name: s for s in infer_from_directory(self.tmp.name)}
        # .db file plus no other data files → sqlite introspection only
        self.assertIn("book", schemas)
        self.assertTrue(
            any(fk.target_resource == "author" for fk in schemas["book"].foreign_keys)
        )
        self.assertEqual(schemas["author"].row_count, 3)


if __name__ == "__main__":
    unittest.main()
