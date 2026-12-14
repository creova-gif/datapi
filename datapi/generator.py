"""
Datapi Code & Specification Generator.
Generates OpenAPI 3.1, FastAPI app with Pydantic models, Dockerfile, Terraform for Cloud Run, and Docs.
"""

from datetime import date, datetime, timedelta
import json
import pprint
import random
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple
from datapi.analytics import generate_duckdb_analytics_code
from datapi.planner import APIPlan
from datapi.infer import FieldDef, SchemaDef
from datapi.sdk_generator import generate_typescript_sdk
from datapi.python_sdk_generator import generate_python_sdk
from datapi.templates import build_integration_spec


def _is_decimal_field(field: FieldDef) -> bool:
    if getattr(field, "openapi_format", None) == "decimal":
        return True
    py_t = str(getattr(field, "python_type", "")).lower()
    if py_t in ("decimal", "decimal.decimal"):
        return True
    name_lower = getattr(field, "name", "").lower()
    if any(kw in name_lower for kw in ("price", "amount", "balance", "currency")):
        return True
    return False


def _py_type_annotation(field: FieldDef) -> str:
    if _is_decimal_field(field):
        base = "Decimal"
    else:
        mapping = {
            "int": "int",
            "float": "float",
            "bool": "bool",
            "str": "str",
            "datetime": "datetime",
            "date": "date",
            "decimal": "Decimal",
            "Decimal": "Decimal",
        }
        base = mapping.get(field.python_type, "str")
    if field.nullable:
        return f"Optional[{base}] = None"
    return base


def _py_type_annotation_optional(field: FieldDef) -> str:
    if _is_decimal_field(field):
        base = "Decimal"
    else:
        mapping = {
            "int": "int",
            "float": "float",
            "bool": "bool",
            "str": "str",
            "datetime": "datetime",
            "date": "date",
            "decimal": "Decimal",
            "Decimal": "Decimal",
        }
        base = mapping.get(field.python_type, "str")
    return f"Optional[{base}] = None"


def _sqlite_column_kind(field: FieldDef) -> str:
    """Maps an inferred field to a generated SQLite column kind."""
    if field.is_primary_key and field.python_type == "int":
        return "int"
    if _is_decimal_field(field):
        return "decimal"
    return {"int": "int", "float": "float", "bool": "bool"}.get(field.python_type, "str")


def _sqlite_columns_literal(schema: SchemaDef) -> str:
    """Emits a dict literal of generated column names to storage kinds."""
    cols = {f.name: _sqlite_column_kind(f) for f in schema.fields}
    pk = schema.primary_key or "id"
    if pk not in cols:
        pk_field = next((f for f in schema.fields if f.is_primary_key), None)
        cols[pk] = "int" if (pk_field and pk_field.python_type == "int") else "str"
    return repr(cols)


_SQLITE_STORAGE_CODE = '''
# --- SQLite Storage Backend ---
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SQLITE_TYPES = {"int": "INTEGER", "float": "REAL", "bool": "INTEGER", "str": "TEXT", "decimal": "TEXT"}
_JSON_PREFIX = "JSON:"
_ESCAPED_PREFIX = "\\\\"
_META_TABLE = "_datapi_meta"
_NUMERIC_KINDS = ("int", "float", "bool", "decimal")


def _sql_ident(name):
    if not _SAFE_IDENT_RE.fullmatch(str(name)):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return str(name)


class SQLiteStore(MutableMapping):
    """Dict-compatible durable store backed by SQLite (stdlib only).

    Table and column identifiers are validated against the generated schema
    allowlist; all data values are bound parameters, never interpolated.
    """

    def __init__(self, table, db_path, columns, pk):
        self._table = _sql_ident(table)
        self._pk = _sql_ident(pk)
        self._columns = {_sql_ident(k): v for k, v in dict(columns).items()}
        if self._pk not in self._columns:
            raise ValueError(f"Primary key '{self._pk}' is missing from column map")
        self._path = db_path
        col_defs = []
        for name, kind in self._columns.items():
            if name == self._pk:
                sql_type = "INTEGER PRIMARY KEY" if kind == "int" else "TEXT PRIMARY KEY"
            else:
                sql_type = _SQLITE_TYPES[kind]
            col_defs.append(f'"{name}" {sql_type}')
        with self._connect() as conn:
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{self._table}" ({", ".join(col_defs)})'
            )
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{_META_TABLE}" '
                "(name TEXT PRIMARY KEY, value TEXT)"
            )

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def seed(self, records):
        with self._connect() as conn:
            marker = f"seeded:{self._table}"
            cur = conn.execute(
                f'SELECT 1 FROM "{_META_TABLE}" WHERE name = ?', (marker,)
            )
            if cur.fetchone():
                return
            for row in records:
                row = dict(row)
                pk_val = row.get(self._pk)
                if pk_val is None:
                    pk_val = str(uuid.uuid4())
                row[self._pk] = pk_val
                self._write_row(conn, str(pk_val), row, ignore=True)
            conn.execute(
                f'INSERT INTO "{_META_TABLE}" (name, value) VALUES (?, ?)',
                (marker, "1"),
            )

    def _encode(self, col, value):
        kind = self._columns[col]
        if value is None:
            return None
        if (
            isinstance(value, str)
            and not value.strip()
            and kind in _NUMERIC_KINDS
        ):
            return None
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, (dict, list)):
            return _JSON_PREFIX + json.dumps(value, default=str)
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if kind == "bool":
            if isinstance(value, str):
                return 1 if value.strip().lower() in ("true", "1", "yes") else 0
            return 1 if value else 0
        if kind == "int":
            return int(value)
        if kind == "float":
            return float(value)
        if kind == "decimal":
            return str(value)
        if isinstance(value, (int, float)):
            return value
        result = str(value)
        if result.startswith((_JSON_PREFIX, _ESCAPED_PREFIX)):
            result = _ESCAPED_PREFIX + result
        return result

    def _decode(self, col, raw):
        if raw is None:
            return None
        kind = self._columns[col]
        if isinstance(raw, str):
            if raw.startswith(_ESCAPED_PREFIX):
                return raw[len(_ESCAPED_PREFIX):]
            if raw.startswith(_JSON_PREFIX):
                return json.loads(raw[len(_JSON_PREFIX):])
        if kind == "bool":
            if isinstance(raw, str):
                return raw.strip().lower() in ("true", "1", "yes")
            return bool(raw)
        if kind == "int":
            return int(raw)
        if kind == "float":
            return float(raw)
        if kind == "decimal":
            return Decimal(raw)
        return raw

    def _write_row(self, conn, key, row, ignore=False):
        verb = "INSERT OR IGNORE" if ignore else "INSERT OR REPLACE"
        encoded = {c: self._encode(c, row.get(c)) for c in self._columns}
        encoded[self._pk] = self._encode(self._pk, key)
        cols = list(encoded)
        col_list = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f'{verb} INTO "{self._table}" ({col_list}) VALUES ({placeholders})',
            [encoded[c] for c in cols],
        )

    def _decode_row(self, db_row):
        return {c: self._decode(c, db_row[c]) for c in self._columns}

    def _encode_key(self, key):
        try:
            return self._encode(self._pk, key)
        except (TypeError, ValueError):
            raise KeyError(key) from None

    def __getitem__(self, key):
        with self._connect() as conn:
            cur = conn.execute(
                f'SELECT * FROM "{self._table}" WHERE "{self._pk}" = ?',
                (self._encode_key(key),),
            )
            row = cur.fetchone()
        if row is None:
            raise KeyError(key)
        return self._decode_row(row)

    def __setitem__(self, key, value):
        with self._connect() as conn:
            self._write_row(conn, key, dict(value))

    def __delitem__(self, key):
        enc_key = self._encode_key(key)
        with self._connect() as conn:
            cur = conn.execute(
                f'DELETE FROM "{self._table}" WHERE "{self._pk}" = ?',
                (enc_key,),
            )
            if cur.rowcount == 0:
                raise KeyError(key)

    def __iter__(self):
        with self._connect() as conn:
            cur = conn.execute(f'SELECT "{self._pk}" FROM "{self._table}"')
            return iter([str(r[0]) for r in cur.fetchall()])

    def __len__(self):
        with self._connect() as conn:
            cur = conn.execute(f'SELECT COUNT(*) FROM "{self._table}"')
            return int(cur.fetchone()[0])

    def values(self):
        with self._connect() as conn:
            cur = conn.execute(f'SELECT * FROM "{self._table}"')
            return [self._decode_row(r) for r in cur.fetchall()]

    def items(self):
        with self._connect() as conn:
            cur = conn.execute(f'SELECT * FROM "{self._table}"')
            return [
                (str(r[self._pk]), self._decode_row(r)) for r in cur.fetchall()
            ]

    def insert_auto(self, row):
        """Atomically allocate an integer PK inside a single INSERT.

        Returns the new key as a string. Concurrent inserts cannot reuse or
        clobber the same id the way a read-max-then-insert sequence can.
        """
        non_pk = [c for c in self._columns if c != self._pk]
        col_list = ", ".join(f'"{c}"' for c in [self._pk] + non_pk)
        select_list = ", ".join("?" for _ in non_pk)
        params = [self._encode(c, row.get(c)) for c in non_pk]
        with self._connect() as conn:
            for _ in range(3):
                try:
                    cur = conn.execute(
                        f'INSERT INTO "{self._table}" ({col_list}) '
                        f'SELECT COALESCE(MAX("{self._pk}"), 0) + 1, '
                        f"{select_list} "
                        f'FROM "{self._table}"',
                        params,
                    )
                    return str(cur.lastrowid)
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("Could not allocate a unique primary key")
'''


_PG_STORAGE_CODE = '''
# --- PostgreSQL Storage Backend ---
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PG_TYPES = {"int": "BIGINT", "float": "DOUBLE PRECISION", "bool": "BOOLEAN", "str": "TEXT", "decimal": "NUMERIC"}
_JSON_PREFIX = "JSON:"
_ESCAPED_PREFIX = "\\\\"
_META_TABLE = "_datapi_meta"
_NUMERIC_KINDS = ("int", "float", "bool", "decimal")


def _sql_ident(name):
    if not _SAFE_IDENT_RE.fullmatch(str(name)):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return str(name)


class PostgresStore(MutableMapping):
    """Dict-compatible durable store backed by PostgreSQL (stdlib pgwire).

    Table and column identifiers are validated against the generated schema
    allowlist; all data values are sent as bind parameters, never interpolated.
    """

    def __init__(self, table, columns, pk, dsn):
        self._table = _sql_ident(table)
        self._pk = _sql_ident(pk)
        self._columns = {_sql_ident(k): v for k, v in dict(columns).items()}
        if self._pk not in self._columns:
            raise ValueError(f"Primary key '{self._pk}' is missing from column map")
        if not dsn:
            raise RuntimeError(
                "PostgreSQL backend requires DATABASE_URL "
                "(e.g. postgresql://user:pass@host:5432/dbname)"
            )
        self._dsn = dsn
        col_defs = []
        for name, kind in self._columns.items():
            if name == self._pk:
                sql_type = "BIGINT PRIMARY KEY" if kind == "int" else "TEXT PRIMARY KEY"
            else:
                sql_type = _PG_TYPES[kind]
            col_defs.append(f'"{name}" {sql_type}')
        with self._connect() as conn:
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{self._table}" ({", ".join(col_defs)})'
            )
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{_META_TABLE}" '
                "(name TEXT PRIMARY KEY, value TEXT)"
            )

    @contextlib.contextmanager
    def _connect(self):
        conn = PGConnection.from_uri(self._dsn)
        conn.connect()
        try:
            yield conn
        finally:
            conn.close()

    def seed(self, records):
        with self._connect() as conn:
            _, marker_rows, _ = conn.execute(
                f'SELECT 1 FROM "{_META_TABLE}" WHERE name = $1',
                [f"seeded:{self._table}"],
            )
            if marker_rows:
                return
            for row in records:
                row = dict(row)
                pk_val = row.get(self._pk)
                if pk_val is None:
                    pk_val = str(uuid.uuid4())
                row[self._pk] = pk_val
                self._write_row(conn, str(pk_val), row, ignore=True)
            conn.execute(
                f'INSERT INTO "{_META_TABLE}" (name, value) VALUES ($1, $2) '
                "ON CONFLICT (name) DO NOTHING",
                [f"seeded:{self._table}", "1"],
            )

    def _encode(self, col, value):
        kind = self._columns[col]
        if value is None:
            return None
        if (
            isinstance(value, str)
            and not value.strip()
            and kind in _NUMERIC_KINDS
        ):
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (dict, list)):
            return _JSON_PREFIX + json.dumps(value, default=str)
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("true", "1", "yes", "t")
            return bool(value)
        if kind == "int":
            return int(value)
        if kind == "float":
            return float(value)
        if kind == "decimal":
            return str(value)
        if isinstance(value, (int, float)):
            return value
        result = str(value)
        if result.startswith((_JSON_PREFIX, _ESCAPED_PREFIX)):
            result = _ESCAPED_PREFIX + result
        return result

    def _decode(self, col, raw):
        if raw is None:
            return None
        kind = self._columns[col]
        if isinstance(raw, str):
            if raw.startswith(_ESCAPED_PREFIX):
                return raw[len(_ESCAPED_PREFIX):]
            if raw.startswith(_JSON_PREFIX):
                return json.loads(raw[len(_JSON_PREFIX):])
        if kind == "bool":
            if isinstance(raw, str):
                return raw.strip().lower() in ("t", "true", "1", "yes")
            return bool(raw)
        if kind == "int":
            return int(raw)
        if kind == "float":
            return float(raw)
        if kind == "decimal":
            return Decimal(raw)
        return raw

    def _write_row(self, conn, key, row, ignore=False):
        encoded = {c: self._encode(c, row.get(c)) for c in self._columns}
        encoded[self._pk] = self._encode(self._pk, key)
        cols = list(encoded)
        col_list = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join(f"${i + 1}" for i in range(len(cols)))
        params = [encoded[c] for c in cols]
        if ignore:
            sql = (
                f'INSERT INTO "{self._table}" ({col_list}) VALUES ({placeholders}) '
                "ON CONFLICT DO NOTHING"
            )
        else:
            updates = ", ".join(
                f'"{c}" = EXCLUDED."{c}"' for c in cols if c != self._pk
            )
            if updates:
                sql = (
                    f'INSERT INTO "{self._table}" ({col_list}) VALUES ({placeholders}) '
                    f'ON CONFLICT ("{self._pk}") DO UPDATE SET {updates}'
                )
            else:
                sql = (
                    f'INSERT INTO "{self._table}" ({col_list}) VALUES ({placeholders}) '
                    "ON CONFLICT DO NOTHING"
                )
        conn.execute(sql, params)

    def _fetch_all(self, sql, params=None):
        with self._connect() as conn:
            col_names, rows, _ = conn.execute(sql, params)
        out = []
        for row in rows:
            rec = {}
            for name, val in zip(col_names, row):
                rec[name] = (
                    self._decode(name, val) if name in self._columns else val
                )
            out.append(rec)
        return out

    def _fetch_one(self, sql, params=None):
        rows = self._fetch_all(sql, params)
        return rows[0] if rows else None

    def _encode_key(self, key):
        try:
            return self._encode(self._pk, key)
        except (TypeError, ValueError):
            raise KeyError(key) from None

    def __getitem__(self, key):
        row = self._fetch_one(
            f'SELECT * FROM "{self._table}" WHERE "{self._pk}" = $1',
            [self._encode_key(key)],
        )
        if row is None:
            raise KeyError(key)
        return row

    def __setitem__(self, key, value):
        with self._connect() as conn:
            self._write_row(conn, key, dict(value))

    def __delitem__(self, key):
        with self._connect() as conn:
            _, _, tag = conn.execute(
                f'DELETE FROM "{self._table}" WHERE "{self._pk}" = $1',
                [self._encode_key(key)],
            )
            affected = int(tag.rsplit(" ", 1)[-1]) if tag else 0
            if affected == 0:
                raise KeyError(key)

    def __iter__(self):
        rows = self._fetch_all(f'SELECT "{self._pk}" FROM "{self._table}"')
        return iter([str(r[self._pk]) for r in rows])

    def __len__(self):
        rows = self._fetch_all(f'SELECT COUNT(*) AS n FROM "{self._table}"')
        return int(rows[0]["n"])

    def values(self):
        return self._fetch_all(f'SELECT * FROM "{self._table}"')

    def items(self):
        rows = self._fetch_all(f'SELECT * FROM "{self._table}"')
        return [(str(r[self._pk]), r) for r in rows]

    def insert_auto(self, row):
        """Atomically allocate an integer PK inside a single INSERT.

        Returns the new key as a string. Concurrent inserts cannot reuse or
        clobber the same id the way a read-max-then-insert sequence can.
        """
        non_pk = [c for c in self._columns if c != self._pk]
        col_list = ", ".join(f'"{c}"' for c in [self._pk] + non_pk)
        select_list = ", ".join(f"${i + 1}" for i in range(len(non_pk)))
        params = [self._encode(c, row.get(c)) for c in non_pk]
        sql = (
            f'INSERT INTO "{self._table}" ({col_list}) '
            f'SELECT COALESCE(MAX("{self._pk}"), 0) + 1, {select_list} '
            f'FROM "{self._table}" RETURNING "{self._pk}"'
        )
        for _ in range(3):
            try:
                with self._connect() as conn:
                    _, rows, _ = conn.execute(sql, params)
                return str(rows[0][0])
            except Exception as exc:
                if getattr(exc, "code", "") == "23505":
                    continue
                raise
        raise RuntimeError("Could not allocate a unique primary key")
'''


def _generate_synthetic_record(schema: SchemaDef, idx: int) -> Dict[str, Any]:
    row: Dict[str, Any] = {}
    for f in schema.fields:
        if f.openapi_format == "uuid":
            row[f.name] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{schema.resource_name}/{f.name}/{idx}"))
        elif f.is_primary_key:
            row[f.name] = idx if f.python_type == "int" else f"ID_{idx:04d}"
        elif f.enum_values:
            row[f.name] = random.choice(f.enum_values)
        elif f.openapi_format == "email":
            row[f.name] = f"user_{idx}@example.com"
        elif f.openapi_format == "date":
            row[f.name] = (date.today() - timedelta(days=idx * 3)).isoformat()
        elif f.openapi_format == "date-time":
            row[f.name] = (datetime.now() - timedelta(hours=idx * 6)).isoformat()
        elif _is_decimal_field(f):
            row[f.name] = round(19.99 + (idx * 5.5), 2)
        elif f.python_type == "int":
            row[f.name] = idx * 10
        elif f.python_type == "float":
            row[f.name] = round(19.99 + (idx * 5.5), 2)
        elif f.python_type == "bool":
            row[f.name] = idx % 2 == 0
        else:
            row[f.name] = f"Sample {f.name.replace('_', ' ').capitalize()} {idx}"
    return row


def _build_resource_components(schema: SchemaDef) -> Dict[str, Any]:
    res_title = schema.resource_name.capitalize()
    properties: Dict[str, Any] = {}
    required_fields: List[str] = []

    for f in schema.fields:
        if _is_decimal_field(f):
            prop: Dict[str, Any] = {"type": "number", "format": "decimal", "description": f.description}
        else:
            prop: Dict[str, Any] = {"type": f.openapi_type, "description": f.description}
            if f.openapi_format:
                prop["format"] = f.openapi_format
        if f.enum_values:
            prop["enum"] = f.enum_values
        if f.example is not None:
            prop["example"] = f.example
        properties[f.name] = prop
        if not f.nullable and not f.is_primary_key:
            required_fields.append(f.name)

    return {
        f"{res_title}Base": {
            "type": "object",
            "properties": properties,
            "required": required_fields,
        },
        f"{res_title}Create": {
            "type": "object",
            "properties": {k: v for k, v in properties.items() if k != schema.primary_key},
            "required": [r for r in required_fields if r != schema.primary_key],
        },
        f"{res_title}Update": {
            "type": "object",
            "properties": {k: v for k, v in properties.items() if k != schema.primary_key},
        },
        f"{res_title}Response": {
            "type": "object",
            "properties": properties,
            "required": list(properties.keys()),
        },
        f"{res_title}ListResponse": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"$ref": f"#/components/schemas/{res_title}Response"},
                },
                "total": {"type": "integer"},
                "next_cursor": {"type": "string"},
                "has_more": {"type": "boolean"},
                "pagination": {"$ref": "#/components/schemas/PaginationMetadata"},
            },
            "required": ["items", "total", "has_more"],
        },
    }


def _build_resource_paths(schema: SchemaDef, plan: APIPlan) -> Dict[str, Any]:
    res_title = schema.resource_name.capitalize()
    res_path = f"/{schema.plural_name}"
    pk = schema.primary_key or "id"
    item_path = f"{res_path}/{{{pk}}}"

    list_op: Dict[str, Any] = {
        "summary": f"List {schema.plural_name}",
        "tags": [res_title],
        "parameters": [
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "default": 20},
                "description": "Max number of items to return",
            },
            {
                "name": "offset",
                "in": "query",
                "schema": {"type": "integer", "default": 0},
                "description": "Offset for pagination",
            },
            {
                "name": "cursor",
                "in": "query",
                "schema": {"type": "string"},
                "description": "Cursor token for keyset pagination",
            },
            {
                "name": "sort",
                "in": "query",
                "schema": {"type": "string"},
                "description": "Sort field (prefix with '-' for descending)",
            },
        ],
        "responses": {
            "200": {
                "description": "Successful retrieval",
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{res_title}ListResponse"}
                    }
                },
            }
        },
    }

    if plan.search_enabled:
        list_op["parameters"].append(
            {
                "name": "q",
                "in": "query",
                "schema": {"type": "string"},
                "description": "Free-text search query across string fields",
            }
        )

    for filter_f in plan.filter_fields:
        f_def = next((f for f in schema.fields if f.name == filter_f), None)
        f_type = f_def.openapi_type if f_def else "string"
        list_op["parameters"].append(
            {
                "name": filter_f,
                "in": "query",
                "schema": {"type": f_type},
                "description": f"Filter by exact {filter_f}",
            }
        )

    paths: Dict[str, Any] = {res_path: {"get": list_op}}

    if plan.allow_create:
        paths[res_path]["post"] = {
            "summary": f"Create a new {schema.resource_name}",
            "tags": [res_title],
            "parameters": [
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                    "description": "Unique key to ensure idempotent request processing",
                }
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{res_title}Create"}
                    }
                },
            },
            "responses": {
                "201": {
                    "description": "Created successfully",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{res_title}Response"}
                        }
                    },
                }
            },
        }

    paths[item_path] = {
        "get": {
            "summary": f"Get {schema.resource_name} by ID",
            "tags": [res_title],
            "parameters": [
                {
                    "name": pk,
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "200": {
                    "description": "Item details",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{res_title}Response"}
                        }
                    },
                },
                "404": {"description": "Resource not found"},
            },
        }
    }

    if plan.allow_update:
        paths[item_path]["patch"] = {
            "summary": f"Update {schema.resource_name}",
            "tags": [res_title],
            "parameters": [
                {
                    "name": pk,
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{res_title}Update"}
                    }
                },
            },
            "responses": {
                "200": {
                    "description": "Updated item",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{res_title}Response"}
                        }
                    },
                },
                "404": {"description": "Resource not found"},
            },
        }

    if plan.allow_delete:
        paths[item_path]["delete"] = {
            "summary": f"Delete {schema.resource_name}",
            "tags": [res_title],
            "parameters": [
                {
                    "name": pk,
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {
                "204": {"description": "Item successfully deleted"},
                "404": {"description": "Resource not found"},
            },
        }

    return paths


def generate_openapi_spec(plan: APIPlan) -> Dict[str, Any]:
    schemas = getattr(plan, "all_schemas", [plan.schema])

    components: Dict[str, Any] = {
        "schemas": {
            "PaginationMetadata": {
                "type": "object",
                "properties": {
                    "total": {"type": "integer"},
                    "limit": {"type": "integer"},
                    "offset": {"type": "integer"},
                    "next_cursor": {"type": "string"},
                    "has_more": {"type": "boolean"},
                },
            },
            "ProblemDetails": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "integer"},
                    "detail": {},
                    "instance": {"type": "string"},
                },
                "required": ["type", "title", "status", "detail", "instance"],
            },
        }
    }

    for s in schemas:
        components["schemas"].update(_build_resource_components(s))

    if plan.auth_enabled:
        components["securitySchemes"] = {
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "Standard API Key Authentication",
            }
        }

    spec: Dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": plan.title,
            "version": plan.version,
            "description": plan.description,
        },
        "servers": [{"url": "/", "description": "Local & Cloud Run base path"}],
        "paths": {},
        "components": components,
    }

    if plan.auth_enabled:
        spec["security"] = [{"ApiKeyAuth": []}]

    for s in schemas:
        spec["paths"].update(_build_resource_paths(s, plan))

    return spec


def _fk_target_is_known(fk: Any, parent: SchemaDef) -> bool:
    """Whether the generated store can verify `fk`: its target is a parent field, or introspection's "id" fallback."""
    names = {f.name for f in parent.fields}
    return fk.target_field in names or fk.target_field == (parent.primary_key or "id") or fk.target_field == "id"


def _fk_references(schema: SchemaDef, plan: APIPlan) -> List[Tuple[Any, SchemaDef]]:
    """Foreign keys of `schema` whose target resource is part of this plan.

    One reference per column: introspected (declared) keys come before name-based guesses, so the first wins.
    """
    refs = []
    seen = set()
    for fk in getattr(schema, "foreign_keys", []) or []:
        if fk.field_name in seen:
            continue
        parent = next((p for p in plan.all_schemas if p.resource_name == fk.target_resource), None)
        if parent is not None and _fk_target_is_known(fk, parent):
            seen.add(fk.field_name)
            refs.append((fk, parent))
    return refs


def _fk_check_call(schema: SchemaDef, plan: APIPlan, record_expr: str) -> str:
    if not _fk_references(schema, plan):
        return ""
    return f"    _check_{schema.resource_name}_references({record_expr})\n"


def _fk_check_helper(schema: SchemaDef, plan: APIPlan) -> str:
    """Emit a guard that rejects writes pointing at a parent row that does not exist."""
    refs = _fk_references(schema, plan)
    if not refs:
        return ""
    checks = []
    for fk, parent in refs:
        # Introspection falls back to "id" when REFERENCES names no column; that means the parent's primary key.
        if fk.target_field == (parent.primary_key or "id") or fk.target_field not in {f.name for f in parent.fields}:
            missing = f"str(value) not in db_{parent.plural_name}"
        else:
            missing = (
                f'not any(str(row.get("{fk.target_field}")) == str(value) '
                f"for row in db_{parent.plural_name}.values())"
            )
        checks.append(f'''    value = record.get("{fk.field_name}")
    if value is not None and {missing}:
        raise HTTPException(
            status_code=422,
            detail="{fk.field_name} does not match any existing {parent.resource_name}",
        )''')
    body = "\n".join(checks)
    return f'''

def _check_{schema.resource_name}_references(record: Dict[str, Any]) -> None:
{body}
'''


def generate_fastapi_code(plan: APIPlan) -> str:
    schema = plan.schema
    res_title = schema.resource_name.capitalize()
    pk = schema.primary_key or "id"

    # Build Pydantic model definitions
    create_fields_code = []
    response_fields_code = []
    update_fields_code = []

    for f in schema.fields:
        if f.name != pk:
            create_fields_code.append(f"    {f.name}: {_py_type_annotation(f)}")
            update_fields_code.append(f"    {f.name}: {_py_type_annotation_optional(f)}")
        response_fields_code.append(f"    {f.name}: {_py_type_annotation(f)}")

    create_fields_str = "\n".join(create_fields_code) or "    pass"
    response_fields_str = "\n".join(response_fields_code)
    update_fields_str = "\n".join(update_fields_code) or "    pass"

    # Filters arguments for list endpoint
    filter_args = []
    filter_checks = []
    for ff in plan.filter_fields:
        f_def = next((f for f in schema.fields if f.name == ff), None)
        if f_def and _is_decimal_field(f_def):
            annot = "Decimal"
        else:
            py_t = f_def.python_type if f_def else "str"
            py_t_map = {"int": "int", "float": "float", "bool": "bool", "str": "str", "datetime": "datetime", "date": "date"}
            annot = py_t_map.get(py_t, "str")
        filter_args.append(f"{ff}: Optional[{annot}] = Query(None, description='Filter by {ff}')")
        filter_checks.append(f"    if {ff} is not None:\n        results = [x for x in results if str(x.get('{ff}')) == str({ff})]")

    filter_args_str = ", ".join(filter_args)
    if filter_args_str:
        filter_args_str = ", " + filter_args_str
    filter_checks_str = "\n".join(filter_checks)

    # Seed or mock data
    records = list(schema.sample_records)
    if plan.mock_count > len(records):
        needed = plan.mock_count - len(records)
        start_idx = len(records) + 1
        for i in range(needed):
            records.append(_generate_synthetic_record(schema, start_idx + i))

    seed_json = pprint.pformat(json.loads(json.dumps(records, default=str)), indent=4, sort_dicts=False)

    health_counts = ", ".join(f'"{s.plural_name}": len(db_{s.plural_name})' for s in plan.all_schemas)

    # Storage backend block
    storage_imports = ""
    if plan.db_backend == "sqlite":
        storage_imports = "import contextlib\nimport re\nimport sqlite3\nfrom collections.abc import MutableMapping\n"
        storage_block = "# --- Durable SQLite Data Store ---" + _SQLITE_STORAGE_CODE + f'''
DATABASE_PATH = os.getenv("DATABASE_PATH", "data.db")

INITIAL_RECORDS: List[Dict[str, Any]] = {seed_json}

db = SQLiteStore("{schema.plural_name}", DATABASE_PATH, {_sqlite_columns_literal(schema)}, "{pk}")
db.seed(INITIAL_RECORDS)
db_{schema.plural_name} = db'''
    elif plan.db_backend == "postgres":
        storage_imports = "import contextlib\nimport re\nfrom collections.abc import MutableMapping\nfrom app.pgwire import PGConnection\n"
        storage_block = "# --- Durable PostgreSQL Data Store ---" + _PG_STORAGE_CODE + f'''
DATABASE_URL = os.getenv("DATABASE_URL", "")

INITIAL_RECORDS: List[Dict[str, Any]] = {seed_json}

db = PostgresStore("{schema.plural_name}", {_sqlite_columns_literal(schema)}, "{pk}", DATABASE_URL)
db.seed(INITIAL_RECORDS)
db_{schema.plural_name} = db'''
    else:
        storage_block = f'''# --- In-Memory Database / Data Store ---
INITIAL_RECORDS: List[Dict[str, Any]] = {seed_json}

db: Dict[str, Dict[str, Any]] = {{}}
for row in INITIAL_RECORDS:
    item_id = str(row.get("{pk}") or uuid.uuid4())
    row["{pk}"] = item_id
    db[item_id] = row
db_{schema.plural_name} = db'''

    # Auth block: scoped API-key authorization. `API_KEYS` holds a JSON map of
    # key -> comma-separated scopes ("read", "write"). The legacy single
    # `API_KEY` env var still works and grants both scopes. All comparisons are
    # constant-time; unknown keys get 401, valid keys missing a scope get 403.
    auth_imports = ""
    read_security = ""
    write_security = ""
    if plan.auth_enabled:
        auth_imports = """
import hmac
import os
from fastapi.security import APIKeyHeader
from fastapi import Security, Depends

API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


def _load_api_key_scopes() -> Dict[str, set]:
    scopes_map: Dict[str, set] = {}
    raw = os.getenv("API_KEYS")
    if raw:
        try:
            mapping = json.loads(raw)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="API_KEYS is set but is not valid JSON",
            )
        scopes_map = {
            str(k): {s.strip() for s in str(v).split(",") if s.strip()}
            for k, v in mapping.items()
        }
    single = os.getenv("API_KEY")
    if single:
        scopes_map.setdefault(single, {"read", "write"})
    if not scopes_map:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API key auth is enabled but neither API_KEYS nor API_KEY is set",
        )
    return scopes_map


def require_scope(scope: str):
    def _dependency(api_key: Optional[str] = Security(api_key_header)):
        key_scopes = _load_api_key_scopes()
        matched = None
        if api_key:
            for candidate, scopes in key_scopes.items():
                if hmac.compare_digest(api_key.encode(), candidate.encode()):
                    matched = scopes
                    break
        if matched is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing API Key",
            )
        if scope not in matched:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key lacks required scope: {scope}",
            )
        return api_key

    return _dependency
"""
        read_security = ', dependencies=[Depends(require_scope("read"))]'
        write_security = ', dependencies=[Depends(require_scope("write"))]'

    code = f'''"""
{plan.title} - Production FastAPI Service.
Generated by Datapi Engine.
"""

import base64
from datetime import date, datetime
from decimal import Decimal
import http
import json
import os
import time
from typing import Any, Dict, List, Optional
import uuid
{storage_imports}
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
{auth_imports}

app = FastAPI(
    title="{plan.title}",
    version="{plan.version}",
    description="{plan.description}",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

# --- RFC 7807 Problem Details Exception Handlers ---

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    try:
        phrase = http.HTTPStatus(exc.status_code).phrase
    except ValueError:
        phrase = "HTTP Error"
    status_slug = phrase.lower().replace(" ", "-")
    return JSONResponse(
        status_code=exc.status_code,
        content={{
            "type": f"urn:problem-type:{{status_slug}}",
            "title": phrase,
            "status": exc.status_code,
            "detail": exc.detail,
            "instance": request.url.path,
        }},
        media_type="application/problem+json",
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    status_code = 422
    return JSONResponse(
        status_code=status_code,
        content={{
            "type": "urn:problem-type:validation-error",
            "title": "Unprocessable Entity",
            "status": status_code,
            "detail": jsonable_encoder(exc.errors()),
            "instance": request.url.path,
        }},
        media_type="application/problem+json",
    )


# --- Scalar Modern Interactive API Reference ---
@app.get("/scalar", response_class=HTMLResponse, include_in_schema=False)
def scalar_docs():
    return """
    <!doctype html>
    <html>
      <head>
        <title>{plan.title} - Scalar Reference</title>
        <meta charset="utf-8" />
        <meta name="viewport" content="width=device-width, initial-scale=1" />
      </head>
      <body>
        <script
          id="api-reference"
          data-url="/openapi.json"
          data-configuration='{{"theme":"purple"}}'>
        </script>
        <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script>
      </body>
    </html>
    """

_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins or ["*"],
    allow_credentials=bool(_cors_origins and "*" not in _cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Data Models ---

class {res_title}Create(BaseModel):
{create_fields_str}


class {res_title}Update(BaseModel):
{update_fields_str}


class {res_title}Response(BaseModel):
    model_config = ConfigDict(from_attributes=True)
{response_fields_str}


class PaginationMetadata(BaseModel):
    total: int
    limit: int
    offset: int
    next_cursor: Optional[str] = None
    has_more: bool = False


class {res_title}ListResponse(BaseModel):
    items: List[{res_title}Response]
    total: int
    next_cursor: Optional[str] = None
    has_more: bool = False
    pagination: Optional[PaginationMetadata] = None


{storage_block}

# --- Idempotency Cache ---
IDEMPOTENCY_CACHE: Dict[str, Dict[str, Any]] = {{}}
IDEMPOTENCY_TTL_SECONDS = 300


# --- Health Probe for Cloud Run ---

@app.get("/healthz", tags=["System"])
def health_check():
    resources = {{{health_counts}}}
    return {{"status": "healthy", "service": "{schema.resource_name}-api", "records_count": sum(resources.values()), "resources": resources}}


# --- Resource Endpoints ---

@app.get(
    "/{schema.plural_name}",
    response_model={res_title}ListResponse,
    summary="List {schema.plural_name}",
    tags=["{res_title}"]{read_security},
)
def list_{schema.plural_name}(
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    offset: int = Query(0, ge=0, description="Page offset"),
    cursor: Optional[str] = Query(None, description="Cursor for keyset pagination"),
    sort: Optional[str] = Query(None, description="Sort field (prefix with '-' for descending)"),
    q: Optional[str] = Query(None, description="Search query across text fields"){filter_args_str}
):
    results = list(db.values())

    if q:
        query = q.lower()
        results = [
            item for item in results
            if any(query in str(v).lower() for v in item.values() if v is not None)
        ]

{filter_checks_str}

    # Sorting
    if sort:
        reverse = sort.startswith("-")
        sort_key = sort[1:] if reverse else sort
        def _sort_val(x):
            v = x.get(sort_key)
            if v is None:
                return (1, "")
            try:
                return (0, v)
            except Exception:
                return (0, str(v))
        try:
            results = sorted(results, key=_sort_val, reverse=reverse)
        except TypeError:
            results = sorted(results, key=lambda x: str(x.get(sort_key, "")), reverse=reverse)

    total = len(results)

    # Keyset / Cursor pagination
    last_id = None
    if cursor:
        try:
            cursor_data = json.loads(base64.b64decode(cursor.encode("utf-8")).decode("utf-8"))
            last_id = cursor_data.get("id")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid cursor token")

    def _is_greater(item_val, cursor_val):
        try:
            return int(item_val) > int(cursor_val)
        except (ValueError, TypeError):
            return str(item_val) > str(cursor_val)

    if last_id is not None:
        results = [x for x in results if _is_greater(x.get("{pk}", x.get("id")), last_id)]

    if cursor is not None:
        paged_items = results[:limit]
        has_more = len(results) > limit
    else:
        paged_items = results[offset : offset + limit]
        has_more = (offset + limit) < total

    next_cursor = None
    if has_more and paged_items:
        last_item_id = paged_items[-1].get("{pk}")
        if last_item_id is None:
            last_item_id = paged_items[-1].get("id")
        next_cursor = base64.b64encode(json.dumps({{"id": last_item_id}}).encode("utf-8")).decode("utf-8")

    return {{
        "items": paged_items,
        "total": total,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "pagination": {{
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }},
    }}


@app.get(
    "/{schema.plural_name}/{{{pk}}}",
    response_model={res_title}Response,
    summary="Get {schema.resource_name} by ID",
    tags=["{res_title}"]{read_security},
)
def get_{schema.resource_name}({pk}: str):
    if {pk} not in db:
        raise HTTPException(status_code=404, detail="{schema.resource_name.capitalize()} not found")
    return db[{pk}]
'''

    if plan.allow_create:
        pk_field = next((f for f in schema.fields if f.name == pk), None)
        if pk_field and pk_field.python_type == "int":
            id_gen_logic = """    int_keys = [int(k) for k in db.keys() if str(k).isdigit()]
    new_id = (max(int_keys) + 1) if int_keys else 1"""
            if plan.db_backend in ("sqlite", "postgres"):
                id_gen_logic = """    new_id = db.insert_auto(payload.model_dump())"""
        else:
            id_gen_logic = """    new_id = str(uuid.uuid4())"""

        code += f'''
@app.post(
    "/{schema.plural_name}",
    response_model={res_title}Response,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new {schema.resource_name}",
    tags=["{res_title}"]{write_security},
)
def create_{schema.resource_name}(
    payload: {res_title}Create,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    now = time.time()
    if idempotency_key:
        cached = IDEMPOTENCY_CACHE.get(idempotency_key)
        if cached:
            created_at = cached.get("timestamp", 0)
            if now - created_at < IDEMPOTENCY_TTL_SECONDS:
                return JSONResponse(
                    content=cached["data"],
                    status_code=status.HTTP_201_CREATED,
                    headers={{"X-Cache-Lookup": "HIT"}},
                )
            else:
                IDEMPOTENCY_CACHE.pop(idempotency_key, None)

{_fk_check_call(schema, plan, "payload.model_dump()")}{id_gen_logic}
    record = payload.model_dump()
    record["{pk}"] = new_id
    db[str(new_id)] = record
    if idempotency_key:
        response.headers["X-Cache-Lookup"] = "MISS"
        IDEMPOTENCY_CACHE[idempotency_key] = {{
            "timestamp": now,
            "data": jsonable_encoder(record),
        }}
    return record
'''

    if plan.allow_update:
        code += f'''
@app.patch(
    "/{schema.plural_name}/{{{pk}}}",
    response_model={res_title}Response,
    summary="Update {schema.resource_name}",
    tags=["{res_title}"]{write_security},
)
def update_{schema.resource_name}({pk}: str, payload: {res_title}Update):
    if {pk} not in db:
        raise HTTPException(status_code=404, detail="{schema.resource_name.capitalize()} not found")

    existing = db[{pk}]
    updates = payload.model_dump(exclude_unset=True)
{_fk_check_call(schema, plan, "updates")}    existing.update(updates)
    db[{pk}] = existing
    return existing
'''

    if plan.allow_delete:
        code += f'''
@app.delete(
    "/{schema.plural_name}/{{{pk}}}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete {schema.resource_name}",
    tags=["{res_title}"]{write_security},
)
def delete_{schema.resource_name}({pk}: str):
    if {pk} not in db:
        raise HTTPException(status_code=404, detail="{schema.resource_name.capitalize()} not found")
    del db[{pk}]
    return None
'''

    extra_schemas = [s for s in getattr(plan, "all_schemas", [plan.schema]) if s.resource_name != schema.resource_name]
    for s in extra_schemas:
        s_title = s.resource_name.capitalize()
        s_res = s.resource_name
        s_pk = s.primary_key or "id"
        s_plural = s.plural_name

        s_create_fields_code = []
        s_response_fields_code = []
        s_update_fields_code = []

        for f in s.fields:
            if f.name != s_pk:
                s_create_fields_code.append(f"    {f.name}: {_py_type_annotation(f)}")
                s_update_fields_code.append(f"    {f.name}: {_py_type_annotation_optional(f)}")
            s_response_fields_code.append(f"    {f.name}: {_py_type_annotation(f)}")

        s_create_fields_str = "\n".join(s_create_fields_code) or "    pass"
        s_response_fields_str = "\n".join(s_response_fields_code)
        s_update_fields_str = "\n".join(s_update_fields_code) or "    pass"

        s_records = list(s.sample_records)
        s_seed_json = pprint.pformat(json.loads(json.dumps(s_records, default=str)), indent=4, sort_dicts=False)

        if plan.db_backend == "sqlite":
            s_store_header = f"# --- Durable SQLite Store for {s_plural} ---"
            s_store_block = f'''db_{s_plural} = SQLiteStore("{s_plural}", DATABASE_PATH, {_sqlite_columns_literal(s)}, "{s_pk}")
db_{s_plural}.seed(INITIAL_RECORDS_{s_plural.upper()})'''
        elif plan.db_backend == "postgres":
            s_store_header = f"# --- Durable PostgreSQL Store for {s_plural} ---"
            s_store_block = f'''db_{s_plural} = PostgresStore("{s_plural}", {_sqlite_columns_literal(s)}, "{s_pk}", DATABASE_URL)
db_{s_plural}.seed(INITIAL_RECORDS_{s_plural.upper()})'''
        else:
            s_store_header = f"# --- In-Memory Database for {s_plural} ---"
            s_store_block = f'''db_{s_plural}: Dict[str, Dict[str, Any]] = {{}}
for row in INITIAL_RECORDS_{s_plural.upper()}:
    item_id = str(row.get("{s_pk}") or uuid.uuid4())
    row["{s_pk}"] = item_id
    db_{s_plural}[item_id] = row'''

        s_pk_field = next((f for f in s.fields if f.name == s_pk), None)
        if s_pk_field and s_pk_field.python_type == "int":
            s_id_gen = f"""    int_keys = [int(k) for k in db_{s_plural}.keys() if str(k).isdigit()]
    new_id = (max(int_keys) + 1) if int_keys else 1"""
            if plan.db_backend in ("sqlite", "postgres"):
                s_id_gen = f"""    new_id = db_{s_plural}.insert_auto(payload.model_dump())"""
        else:
            s_id_gen = """    new_id = str(uuid.uuid4())"""

        code += f'''

# --- Data Models for {s_title} ---

class {s_title}Create(BaseModel):
{s_create_fields_str}


class {s_title}Update(BaseModel):
{s_update_fields_str}


class {s_title}Response(BaseModel):
    model_config = ConfigDict(from_attributes=True)
{s_response_fields_str}


class {s_title}ListResponse(BaseModel):
    items: List[{s_title}Response]
    total: int
    next_cursor: Optional[str] = None
    has_more: bool = False
    pagination: Optional[PaginationMetadata] = None


{s_store_header}
INITIAL_RECORDS_{s_plural.upper()}: List[Dict[str, Any]] = {s_seed_json}

{s_store_block}


# --- Resource Endpoints for {s_plural} ---

@app.get(
    "/{s_plural}",
    response_model={s_title}ListResponse,
    summary="List {s_plural}",
    tags=["{s_title}"]{read_security},
)
def list_{s_plural}(
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    offset: int = Query(0, ge=0, description="Page offset"),
    cursor: Optional[str] = Query(None, description="Cursor for keyset pagination"),
    sort: Optional[str] = Query(None, description="Sort field (prefix with '-' for descending)"),
    q: Optional[str] = Query(None, description="Search query across text fields"),
):
    results = list(db_{s_plural}.values())
    if q:
        query = q.lower()
        results = [
            item for item in results
            if any(query in str(v).lower() for v in item.values() if v is not None)
        ]

    if sort:
        reverse = sort.startswith("-")
        sort_key = sort[1:] if reverse else sort
        def _sort_val(x):
            v = x.get(sort_key)
            if v is None:
                return (1, "")
            try:
                return (0, v)
            except Exception:
                return (0, str(v))
        try:
            results = sorted(results, key=_sort_val, reverse=reverse)
        except TypeError:
            results = sorted(results, key=lambda x: str(x.get(sort_key, "")), reverse=reverse)

    total = len(results)
    last_id = None
    if cursor:
        try:
            cursor_data = json.loads(base64.b64decode(cursor.encode("utf-8")).decode("utf-8"))
            last_id = cursor_data.get("id")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid cursor token")

    def _is_greater(item_val, cursor_val):
        try:
            return int(item_val) > int(cursor_val)
        except (ValueError, TypeError):
            return str(item_val) > str(cursor_val)

    if last_id is not None:
        results = [x for x in results if _is_greater(x.get("{s_pk}", x.get("id")), last_id)]

    if cursor is not None:
        paged_items = results[:limit]
        has_more = len(results) > limit
    else:
        paged_items = results[offset : offset + limit]
        has_more = (offset + limit) < total

    next_cursor = None
    if has_more and paged_items:
        last_item_id = paged_items[-1].get("{s_pk}")
        if last_item_id is None:
            last_item_id = paged_items[-1].get("id")
        next_cursor = base64.b64encode(json.dumps({{"id": last_item_id}}).encode("utf-8")).decode("utf-8")

    return {{
        "items": paged_items,
        "total": total,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "pagination": {{
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }},
    }}


@app.get(
    "/{s_plural}/{{{s_pk}}}",
    response_model={s_title}Response,
    summary="Get {s_res} by ID",
    tags=["{s_title}"]{read_security},
)
def get_{s_res}({s_pk}: str):
    if {s_pk} not in db_{s_plural}:
        raise HTTPException(status_code=404, detail="{s_title} not found")
    return db_{s_plural}[{s_pk}]
'''

        if plan.allow_create:
            code += f'''
@app.post(
    "/{s_plural}",
    response_model={s_title}Response,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new {s_res}",
    tags=["{s_title}"]{write_security},
)
def create_{s_res}(
    payload: {s_title}Create,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    now = time.time()
    if idempotency_key:
        cached = IDEMPOTENCY_CACHE.get(idempotency_key)
        if cached:
            created_at = cached.get("timestamp", 0)
            if now - created_at < IDEMPOTENCY_TTL_SECONDS:
                return JSONResponse(
                    content=cached["data"],
                    status_code=status.HTTP_201_CREATED,
                    headers={{"X-Cache-Lookup": "HIT"}},
                )
            else:
                IDEMPOTENCY_CACHE.pop(idempotency_key, None)

{_fk_check_call(s, plan, "payload.model_dump()")}{s_id_gen}
    record = payload.model_dump()
    record["{s_pk}"] = new_id
    db_{s_plural}[str(new_id)] = record
    if idempotency_key:
        response.headers["X-Cache-Lookup"] = "MISS"
        IDEMPOTENCY_CACHE[idempotency_key] = {{
            "timestamp": now,
            "data": jsonable_encoder(record),
        }}
    return record
'''

        if plan.allow_update:
            code += f'''
@app.patch(
    "/{s_plural}/{{{s_pk}}}",
    response_model={s_title}Response,
    summary="Update {s_res}",
    tags=["{s_title}"]{write_security},
)
def update_{s_res}({s_pk}: str, payload: {s_title}Update):
    if {s_pk} not in db_{s_plural}:
        raise HTTPException(status_code=404, detail="{s_title} not found")

    existing = db_{s_plural}[{s_pk}]
    updates = payload.model_dump(exclude_unset=True)
{_fk_check_call(s, plan, "updates")}    existing.update(updates)
    db_{s_plural}[{s_pk}] = existing
    return existing
'''

        if plan.allow_delete:
            code += f'''
@app.delete(
    "/{s_plural}/{{{s_pk}}}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete {s_res}",
    tags=["{s_title}"]{write_security},
)
def delete_{s_res}({s_pk}: str):
    if {s_pk} not in db_{s_plural}:
        raise HTTPException(status_code=404, detail="{s_title} not found")
    del db_{s_plural}[{s_pk}]
    return None
'''

    # Subresource routes for inferred foreign keys: GET /{parents}/{id}/{children}
    for child in plan.all_schemas:
        for fk in getattr(child, "foreign_keys", []) or []:
            parent = next(
                (p for p in plan.all_schemas if p.resource_name == fk.target_resource),
                None,
            )
            if not parent:
                continue
            c_title = child.resource_name.capitalize()
            p_title = parent.resource_name.capitalize()
            p_pk = parent.primary_key or "id"
            code += f'''

@app.get(
    "/{parent.plural_name}/{{{p_pk}}}/{child.plural_name}",
    response_model={c_title}ListResponse,
    summary="List {child.plural_name} belonging to a {parent.resource_name}",
    tags=["{p_title}", "{c_title}"]{read_security},
)
def list_{child.plural_name}_for_{parent.resource_name}(
    {p_pk}: str,
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    offset: int = Query(0, ge=0, description="Page offset"),
):
    if {p_pk} not in db_{parent.plural_name}:
        raise HTTPException(status_code=404, detail="{p_title} not found")
    parent_row = db_{parent.plural_name}[{p_pk}]
    parent_key = str(parent_row.get("{fk.target_field}"))
    results = [
        row for row in db_{child.plural_name}.values()
        if str(row.get("{fk.field_name}")) == parent_key
    ]
    total = len(results)
    has_more = offset + limit < total
    return {{
        "items": results[offset:offset + limit],
        "total": total,
        "next_cursor": None,
        "has_more": has_more,
        "pagination": {{"total": total, "limit": limit, "offset": offset, "has_more": has_more}},
    }}
'''

    if plan.allow_create or plan.allow_update:
        for s in plan.all_schemas:
            code += _fk_check_helper(s, plan)

    code += "\n\n" + generate_duckdb_analytics_code(plan)

    return code


def generate_tests(plan: APIPlan) -> str:
    health_resources = "{" + ", ".join(repr(s.plural_name) for s in plan.all_schemas) + "}"
    schema = plan.schema
    pk = schema.primary_key or "id"

    if plan.auth_enabled:
        auth_setup = 'os.environ.setdefault("API_KEY", "test-api-key")\n'
        auth_header = '{"X-API-Key": os.environ["API_KEY"]}'
        auth_tests = f'''

def test_missing_api_key_rejected():
    response = client.get("/{schema.plural_name}")
    assert response.status_code == 401


def test_invalid_api_key_rejected():
    response = client.get("/{schema.plural_name}", headers={{"X-API-Key": "wrong-key"}})
    assert response.status_code == 401
'''
    else:
        auth_setup = ""
        auth_header = "{}"
        auth_tests = ""

    backend_tests = ""
    db_backend = getattr(plan, "db_backend", "memory")
    if db_backend == "sqlite":
        backend_tests = '''

def test_sqlite_backend_persists_records():
    from app.main import DATABASE_PATH, db, SQLiteStore
    assert isinstance(db, SQLiteStore)
    assert os.path.exists(DATABASE_PATH)
'''
    elif db_backend == "postgres":
        backend_tests = '''

def test_postgres_backend_uses_pgwire_store():
    from app.main import db, PostgresStore
    assert isinstance(db, PostgresStore)
'''

    return f'''"""
Automated Pytest & Contract Test Suite.
Generated by Datapi Engine.
"""

import os

{auth_setup}
from fastapi.testclient import TestClient
from app.main import app  # noqa: E402

client = TestClient(app)
AUTH_HEADERS = {auth_header}


def test_health_check():
    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["records_count"] == sum(data["resources"].values())
    assert set(data["resources"]) == {health_resources}


def test_list_{schema.plural_name}():
    response = client.get("/{schema.plural_name}?limit=5", headers=AUTH_HEADERS)
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert "total" in data
    assert "pagination" in data
    assert len(data["items"]) <= 5


def test_get_{schema.resource_name}_by_id():
    list_res = client.get("/{schema.plural_name}?limit=1", headers=AUTH_HEADERS)
    assert list_res.status_code == 200
    items = list_res.json()["items"]
    if items:
        target_id = items[0]["{pk}"]
        item_res = client.get(f"/{schema.plural_name}/{{target_id}}", headers=AUTH_HEADERS)
        assert item_res.status_code == 200
        assert item_res.json()["{pk}"] == target_id


def test_not_found():
    response = client.get("/{schema.plural_name}/nonexistent-id-9999", headers=AUTH_HEADERS)
    assert response.status_code == 404
    assert response.headers.get("content-type") == "application/problem+json"
    problem = response.json()
    assert problem["status"] == 404
    assert "type" in problem
    assert "title" in problem
    assert "instance" in problem
{auth_tests}{backend_tests}'''


def generate_contract_tests(plan: APIPlan) -> str:
    """Emits a spec-conformance + hostile-input test suite for the project.

    These tests load the generated openapi.json and assert the live service
    honors it: declared routes respond, response envelopes match, the
    RFC-7807 problem+json error contract holds, and hostile inputs are
    rejected without 5xx crashes.
    """
    schema = plan.schema
    res_title = schema.resource_name.capitalize()

    if plan.auth_enabled:
        auth_setup = 'os.environ.setdefault("API_KEY", "test-api-key")\n'
        auth_header = '{"X-API-Key": os.environ["API_KEY"]}'
        auth_contract = f'''

def test_auth_contract_rejects_missing_and_wrong_keys():
    _problem(client.get("/{schema.plural_name}"), 401)
    _problem(client.get("/{schema.plural_name}", headers={{"X-API-Key": "wrong"}}), 401)
'''
    else:
        auth_setup = ""
        auth_header = "{}"
        auth_contract = ""

    # Read-only plans omit the POST route (405), so only emit the create-body
    # check when creation is enabled. A JSON list can never satisfy the
    # generated object model, so this is 422 regardless of field nullability.
    create_contract = ""
    if getattr(plan, "allow_create", True):
        create_contract = f'''

def test_non_object_create_body_is_rejected():
    res = client.post(
        "/{schema.plural_name}",
        headers=AUTH_HEADERS,
        json=[["not", "an", "object"]],
    )
    assert res.status_code == 422
    assert res.headers.get("content-type") == "application/problem+json"
'''

    return f'''"""
OpenAPI contract + hostile-input tests.
Generated by Datapi Engine.
"""

import json
import os
from pathlib import Path

{auth_setup}
from fastapi.testclient import TestClient
from app.main import app  # noqa: E402

client = TestClient(app)
AUTH_HEADERS = {auth_header}
SPEC = json.loads(
    (Path(__file__).resolve().parent.parent / "openapi.json").read_text(encoding="utf-8")
)

PROBLEM_KEYS = {{"type", "title", "status", "instance"}}


def _problem(response, status):
    assert response.status_code == status, response.text
    assert response.headers.get("content-type") == "application/problem+json"
    body = response.json()
    assert PROBLEM_KEYS <= set(body)
    assert body["status"] == status
    return body


def test_spec_declares_openapi_3x_and_routes():
    assert SPEC["openapi"].startswith("3.")
    operations = [(p, m) for p, ms in SPEC["paths"].items() for m in ms]
    assert operations
    assert "/{schema.plural_name}" in SPEC["paths"]


def test_list_response_matches_contract():
    res = client.get("/{schema.plural_name}", headers=AUTH_HEADERS)
    assert res.status_code == 200
    data = res.json()
    assert {{"items", "total", "next_cursor", "has_more", "pagination"}} <= set(data)
    declared = SPEC["paths"]["/{schema.plural_name}"]["get"]["responses"]["200"]
    assert "application/json" in declared["content"]


def test_item_response_contains_declared_properties():
    res = client.get("/{schema.plural_name}?limit=1", headers=AUTH_HEADERS)
    assert res.status_code == 200
    items = res.json()["items"]
    if items:
        declared = SPEC["components"]["schemas"]["{res_title}Response"]["properties"]
        assert set(declared) <= set(items[0])


def test_not_found_uses_problem_json_contract():
    _problem(
        client.get("/{schema.plural_name}/definitely-missing", headers=AUTH_HEADERS),
        404,
    )


def test_validation_errors_use_problem_json_contract():
    _problem(client.get("/{schema.plural_name}?limit=abc", headers=AUTH_HEADERS), 422)
    _problem(client.get("/{schema.plural_name}?limit=99999", headers=AUTH_HEADERS), 422)


def test_hostile_path_inputs_do_not_crash():
    payloads = [
        "'; DROP TABLE {schema.plural_name};--",
        "../../etc/passwd",
        "%00null",
        "A" * 4096,
    ]
    for raw in payloads:
        res = client.get(f"/{schema.plural_name}/{{raw}}", headers=AUTH_HEADERS)
        assert res.status_code in (400, 404), (raw, res.status_code)


def test_hostile_query_and_body_inputs_do_not_crash():
    res = client.get("/{schema.plural_name}?q=" + "A" * 8192, headers=AUTH_HEADERS)
    assert res.status_code == 200
    res = client.get("/{schema.plural_name}?cursor=@@!!@@", headers=AUTH_HEADERS)
    assert res.status_code == 400
{create_contract}{auth_contract}'''

def _badge_ink(bg: str) -> str:
    """Return the higher-contrast ink color ('#1A1206' or '#FFFFFF') for a badge background."""
    try:
        r, g, b = (int(bg[i : i + 2], 16) / 255 for i in (1, 3, 5))
    except (ValueError, IndexError):
        return "#1A1206"

    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    lum = 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)
    ink_lum = 0.0065  # relative luminance of '#1A1206'
    paper_lum = 1.0
    cr_ink = (max(lum, ink_lum) + 0.05) / (min(lum, ink_lum) + 0.05)
    cr_paper = (max(lum, paper_lum) + 0.05) / (min(lum, paper_lum) + 0.05)
    return "#1A1206" if cr_ink >= cr_paper else "#FFFFFF"


def generate_api_docs_html(plan: APIPlan, spec: Dict[str, Any]) -> str:
    """Renders a zero-dependency, brand-aligned static API reference page.

    Emitted to docs/api-reference.html so generated projects ship publishable
    documentation alongside the interactive /scalar explorer.
    """
    def esc(text: Any) -> str:
        return (
            str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    method_colors = {
        "get": "#3DDC97",
        "post": "#F0A93B",
        "patch": "#7DD3FC",
        "put": "#7DD3FC",
        "delete": "#FF5C5C",
    }

    rows = []
    for path, methods in spec.get("paths", {}).items():
        for method, op in methods.items():
            m = method.lower()
            params = op.get("parameters", [])
            param_bits = []
            for p in params:
                required = "<span style='color:#FF5C5C'>*</span>" if p.get("required") else ""
                param_bits.append(f"{esc(p.get('name', ''))}{required}")
            params_html = (
                f"<div class='params'>{', '.join(param_bits)}</div>"
                if param_bits
                else ""
            )
            responses = ", ".join(sorted(op.get("responses", {}).keys()))
            color = method_colors.get(m, "#9AA3AD")
            rows.append(
                f"<div class='ep'>"
                f"<span class='method' style='background:{color};color:{_badge_ink(color)}'>{esc(m.upper())}</span>"
                f"<code class='path'>{esc(path)}</code>"
                f"<span class='summary'>{esc(op.get('summary', ''))}</span>"
                f"<div class='meta'>responses: {esc(responses)}</div>"
                f"{params_html}</div>"
            )

    schema_rows = []
    for name, sdef in spec.get("components", {}).get("schemas", {}).items():
        props = sdef.get("properties", {})
        prop_list = ", ".join(props.keys()) or "—"
        schema_rows.append(
            f"<tr><td><code>{esc(name)}</code></td><td>{esc(prop_list)}</td></tr>"
        )

    auth_note = (
        "<p>All endpoints require the <code>X-API-Key</code> header.</p>"
        if plan.auth_enabled
        else "<p>This service does not require authentication.</p>"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(plan.title)} — API Reference</title>
<style>
  :root {{
    --inkwell: #0D0F12; --panel: #16191E; --line: #2A2F37;
    --signal: #F0A93B; --mint: #3DDC97; --slate-light: #B9C0C9; --text: #E8EAED;
  }}
  body {{ background: var(--inkwell); color: var(--text); margin: 0;
        font-family: 'Instrument Sans', -apple-system, system-ui, sans-serif; }}
  .wrap {{ max-width: 860px; margin: 0 auto; padding: 48px 24px; }}
  h1 {{ font-weight: 700; letter-spacing: -0.02em; margin: 0 0 8px; }}
  h2 {{ color: var(--slate-light); font-size: 14px; text-transform: uppercase;
       letter-spacing: 0.08em; margin: 40px 0 12px; }}
  .tag {{ color: var(--slate-light); font-size: 15px; margin: 0 0 8px; }}
  .ver {{ display: inline-block; background: var(--panel); border: 1px solid var(--line);
         border-radius: 6px; padding: 2px 10px; font-size: 13px; color: var(--mint); }}
  .ep {{ display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px;
        background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
        padding: 12px 16px; margin-bottom: 8px; }}
  .method {{ color: #1A1206; font-weight: 700; font-size: 12px; border-radius: 4px;
            padding: 2px 8px; min-width: 56px; text-align: center; }}
  .path {{ font-family: 'IBM Plex Mono', ui-monospace, Menlo, monospace; font-size: 14px; }}
  .summary {{ color: var(--slate-light); font-size: 14px; flex-basis: 100%; }}
  .meta {{ color: var(--slate-light); font-size: 12px; flex-basis: 100%; }}
  .params {{ color: var(--slate-light); font-size: 13px; flex-basis: 100%;
            font-family: 'IBM Plex Mono', ui-monospace, Menlo, monospace; }}
  table {{ width: 100%; border-collapse: collapse; }}
  td {{ border-top: 1px solid var(--line); padding: 8px 12px; font-size: 14px;
      vertical-align: top; }}
  code {{ font-family: 'IBM Plex Mono', ui-monospace, Menlo, monospace; }}
  footer {{ color: var(--slate-light); font-size: 12px; margin-top: 48px;
           border-top: 1px solid var(--line); padding-top: 16px; }}
</style>
</head>
<body>
<header><h1>{esc(plan.title)}</h1></header>
<main class="wrap">
  <p class="tag">API Reference — generated by <strong>datapi</strong></p>
  <p><span class="ver">v{esc(spec.get('info', {}).get('version', ''))}</span></p>

  <h2>Authentication</h2>
  {auth_note}

  <h2>Endpoints</h2>
  {''.join(rows)}

  <h2>Schemas</h2>
  <table>{''.join(schema_rows)}</table>

  <footer>Generated by datapi — deterministic schema-to-API compiler.
  Interactive docs: <code>/scalar</code>, <code>/docs</code>, <code>/redoc</code>.</footer>
</main>
</body>
</html>
"""


def generate_data_quality_markdown(plan: APIPlan) -> str:
    """Render a per-resource data-quality report from inference statistics."""

    def cell(text: Any) -> str:
        return (
            str(text)
            .replace("|", "\\|")
            .replace("\n", " ")
        )

    sections = []
    for schema in plan.all_schemas:
        rows = []
        warnings = []
        for f in schema.fields:
            if schema.row_count > 0 and f.non_null_count >= 0:
                pct = f.non_null_count / schema.row_count * 100
                completeness = f"{pct:.1f}%"
                if pct < 100:
                    warnings.append(
                        f"`{f.name}` is null in {schema.row_count - f.non_null_count} of {schema.row_count} rows."
                    )
            else:
                completeness = "—"
            fmt = f.openapi_format or "—"
            enum = f"{len(f.enum_values)} values" if f.enum_values else "—"
            example = cell(f.example) if f.example is not None else "—"
            rows.append(
                f"| `{f.name}` | {f.python_type} | {fmt} | {completeness} | "
                f"{'yes' if f.is_primary_key else ''} | {enum} | "
                f"{'yes' if f.is_filter_candidate else ''} | {example} |"
            )

        fk_lines = [
            f"- `{fk.field_name}` → `{fk.target_resource}.{fk.target_field}`"
            for fk in schema.foreign_keys
        ]
        fk_block = "\n".join(fk_lines) if fk_lines else "- none detected"

        warn_block = "\n".join(f"- {w}" for w in warnings) if warnings else "- none"
        row_info = (
            f"{schema.row_count} rows ingested"
            if schema.row_count > 0
            else "row count unavailable"
        )

        sections.append(
            f"""## {schema.resource_name} (`/{schema.plural_name}`)

{row_info}. Primary key: `{schema.primary_key or 'none'}`.

| Field | Type | Format | Completeness | PK | Enum | Filter | Example |
|---|---|---|---|---|---|---|---|
{chr(10).join(rows)}

### Relationships

{fk_block}

### Data-quality notes

{warn_block}
"""
        )

    return f"""# Data Quality Report

Generated by **datapi** from inferred schema statistics. Completeness is
measured over the ingested rows; enum cardinality is sampled (max 50
distinct values tracked during inference).

{''.join(sections)}"""


def generate_dockerfile(db_backend: str = "memory") -> str:
    backend_env = ""
    if db_backend == "sqlite":
        backend_env = """RUN mkdir -p /data && chown appuser:appuser /data
ENV DATABASE_PATH=/data/data.db
"""
    elif db_backend == "postgres":
        backend_env = """# Set DATABASE_URL (postgresql://user:pass@host:5432/db) at runtime
ENV DATABASE_URL=
"""
    return f"""# Lightweight Python container for Google Cloud Run
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    PORT=8080

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --uid 10001 appuser
COPY --chown=appuser:appuser app ./app
{backend_env}USER appuser

# Cloud Run injects PORT (defaults to 8080)
EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${{PORT}}"]
"""


def generate_requirements() -> str:
    return """fastapi>=0.110.0,<1.0.0
uvicorn[standard]>=0.29.0,<1.0.0
pydantic>=2.7.0,<3.0.0
"""


def generate_dev_requirements() -> str:
    return """-r requirements.txt
pytest>=8.0.0
httpx>=0.27.0
"""


def generate_terraform(service_name: str, auth_enabled: bool, db_backend: str = "memory") -> str:
    secret_block = ""
    env_block = ""
    db_secret_block = ""
    db_env_block = ""
    if db_backend == "postgres":
        db_secret_block = f"""
variable "database_url" {{
  type        = string
  sensitive   = true
  description = "PostgreSQL connection string (postgresql://user:pass@host:5432/db)"
}}

resource "google_secret_manager_secret" "database_url" {{
  secret_id = "{service_name}-database-url"
  replication {{
    auto {{}}
  }}
}}

resource "google_secret_manager_secret_version" "database_url_val" {{
  secret      = google_secret_manager_secret.database_url.id
  secret_data = var.database_url
}}

resource "google_secret_manager_secret_iam_member" "database_url_secret_access" {{
  secret_id = google_secret_manager_secret.database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${{data.google_project.project.number}}-compute@developer.gserviceaccount.com"
}}
"""
        db_env_block = """
      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.database_url.secret_id
            version = "latest"
          }
        }
      }
"""
    if auth_enabled:
        secret_block = f"""
variable "api_key" {{
  type        = string
  sensitive   = true
  description = "API key clients must send in the X-API-Key header"
}}

# Secret Manager Secret for API Key
resource "google_secret_manager_secret" "api_key" {{
  secret_id = "{service_name}-api-key"
  replication {{
    auto {{}}
  }}
}}

resource "google_secret_manager_secret_version" "api_key_val" {{
  secret      = google_secret_manager_secret.api_key.id
  secret_data = var.api_key
}}

data "google_project" "project" {{}}

resource "google_secret_manager_secret_iam_member" "cloud_run_secret_access" {{
  secret_id = google_secret_manager_secret.api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${{data.google_project.project.number}}-compute@developer.gserviceaccount.com"
}}
"""
        env_block = """
      env {
        name = "API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.api_key.secret_id
            version = "latest"
          }
        }
      }
"""

    return f"""terraform {{
  required_version = ">= 1.5.0"
  required_providers {{
    google = {{
      source  = "hashicorp/google"
      version = "~> 5.0"
    }}
  }}
}}

variable "project_id" {{
  type        = string
  description = "Google Cloud Project ID"
}}

variable "region" {{
  type        = string
  default     = "us-central1"
  description = "Google Cloud region"
}}

variable "image_tag" {{
  type        = string
  default     = "latest"
  description = "Container image tag"
}}

provider "google" {{
  project = var.project_id
  region  = var.region
}}
{secret_block}{db_secret_block}
# Cloud Run Service (v2)
resource "google_cloud_run_v2_service" "{service_name}" {{
  name     = "{service_name}"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {{
    scaling {{
      min_instance_count = 0
      max_instance_count = 10
    }}

    containers {{
      image = "${{var.region}}-docker.pkg.dev/${{var.project_id}}/{service_name}/{service_name}:${{var.image_tag}}"
      resources {{
        limits = {{
          cpu    = "1000m"
          memory = "512Mi"
        }}
      }}
      ports {{
        container_port = 8080
      }}
      startup_probe {{
        http_get {{
          path = "/healthz"
          port = 8080
        }}
      }}
{env_block}{db_env_block}
    }}
  }}
}}

# Public Invocation
resource "google_cloud_run_v2_service_iam_member" "public_access" {{
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.{service_name}.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}}

output "service_url" {{
  value       = google_cloud_run_v2_service.{service_name}.uri
  description = "Public URL of deployed API"
}}
"""


def generate_readme(plan: APIPlan) -> str:
    schema = plan.schema
    res_title = schema.resource_name.capitalize()
    auth_doc = ""
    auth_curl = ""
    if plan.auth_enabled:
        auth_doc = "\n- **Authentication**: `X-API-Key` required on all resource endpoints. Keys carry scopes: `read` covers GET endpoints, `write` covers POST/PATCH/DELETE. Configure `API_KEYS` as JSON (`{\"k1\": \"read,write\", \"k2\": \"read\"}`), or set `API_KEY` for a single full-access key; requests are rejected (503) until either is set."
        auth_curl = ' -H "X-API-Key: $API_KEY"'
    storage_doc = ""
    db_backend = getattr(plan, "db_backend", "memory")
    if db_backend == "sqlite":
        storage_doc = "\n- **Storage**: Durable SQLite persistence (stdlib `sqlite3`); set `DATABASE_PATH` to override the default `./data.db` location. Note: Cloud Run's filesystem is ephemeral — use this backend for local and persistent-volume deployments."
    elif db_backend == "postgres":
        storage_doc = "\n- **Storage**: Durable PostgreSQL persistence via a vendored stdlib wire client (`app/pgwire.py`, zero dependencies); set `DATABASE_URL` to a `postgresql://` connection string. Connects per operation, so size Cloud Run concurrency accordingly."

    return f"""# {plan.title}

> Auto-generated with **Datapi Engine**

## Overview
- **Resource**: `{schema.resource_name}` (plural: `{schema.plural_name}`)
- **Specification**: OpenAPI 3.1 (`openapi.json` & `openapi.yaml`)
- **Documentation**: `docs/api-reference.html` (static, publishable) + `/scalar`, `/docs`, `/redoc` on the running service
- **Framework**: FastAPI (Python 3.12+), Pydantic v2
- **Deployment Target**: Google Cloud Run (Containerized, auto-scaling 0 -> 10){auth_doc}{storage_doc}

## Quickstart (Local)

### 1. Install dependencies
```bash
pip install -r requirements-dev.txt
```

### 2. Run automated tests
```bash
pytest tests/
```

### 3. Run API server
```bash
{"export API_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" + chr(10) if plan.auth_enabled else ""}uvicorn app.main:app --reload --port 8000
```

### 4. Explore Interactive Docs
- Scalar Modern UI: [http://localhost:8000/scalar](http://localhost:8000/scalar)
- Swagger UI: [http://localhost:8000/docs](http://localhost:8000/docs)
- Redoc UI: [http://localhost:8000/redoc](http://localhost:8000/redoc)
- OpenAPI Spec: [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json)

---

## TypeScript Client SDK

A zero-dependency typed client SDK is automatically emitted to `sdk/client.ts`.

```typescript
import {{ {res_title}Client }} from "./sdk/client";

const client = new {res_title}Client({{
  baseUrl: "http://localhost:8000",
  apiKey: "your-api-key",
}});

// Fully typed response with pagination
const response = await client.list({{ limit: 10, q: "alice" }});
console.log(response.items);
```

---

## Integration Spec

`integration.json` at the project root is a machine-readable connector spec: auth scheme, pagination/error/idempotency conventions, and per-resource field contracts — the document SDK generators and contract tests consume.

---

## API Testing with Curl

### List records (with search & pagination)
```bash
curl -X GET "http://localhost:8000/{schema.plural_name}?limit=5&offset=0"{auth_curl}
```

### Free-text search
```bash
curl -X GET "http://localhost:8000/{schema.plural_name}?q=test"{auth_curl}
```

### Health check
```bash
curl -X GET "http://localhost:8000/healthz"
```
"""


def generate_project(plan: APIPlan, output_dir: Path) -> Dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    app_dir = output_dir / "app"
    tests_dir = output_dir / "tests"
    tf_dir = output_dir / "terraform"
    app_dir.mkdir(exist_ok=True)
    tests_dir.mkdir(exist_ok=True)
    tf_dir.mkdir(exist_ok=True)

    generated_files: Dict[str, str] = {}

    # 1. OpenAPI JSON
    openapi_spec = generate_openapi_spec(plan)
    openapi_json_path = output_dir / "openapi.json"
    with open(openapi_json_path, "w", encoding="utf-8") as f:
        json.dump(openapi_spec, f, indent=2)
    generated_files["openapi.json"] = str(openapi_json_path)

    # 2. FastAPI Code (app/main.py)
    fastapi_code = generate_fastapi_code(plan)
    main_py_path = app_dir / "main.py"
    with open(main_py_path, "w", encoding="utf-8") as f:
        f.write(fastapi_code)
    generated_files["app/main.py"] = str(main_py_path)

    init_py = app_dir / "__init__.py"
    init_py.touch()
    generated_files["app/__init__.py"] = str(init_py)

    if getattr(plan, "db_backend", "memory") == "postgres":
        pgwire_src = Path(__file__).with_name("pgwire.py").read_text(encoding="utf-8")
        pgwire_path = app_dir / "pgwire.py"
        pgwire_path.write_text(pgwire_src, encoding="utf-8")
        generated_files["app/pgwire.py"] = str(pgwire_path)

    # 3. Pytest suite (tests/test_api.py)
    test_code = generate_tests(plan)
    test_py_path = tests_dir / "test_api.py"
    with open(test_py_path, "w", encoding="utf-8") as f:
        f.write(test_code)
    generated_files["tests/test_api.py"] = str(test_py_path)

    contract_code = generate_contract_tests(plan)
    contract_py_path = tests_dir / "test_contract.py"
    with open(contract_py_path, "w", encoding="utf-8") as f:
        f.write(contract_code)
    generated_files["tests/test_contract.py"] = str(contract_py_path)

    test_init = tests_dir / "__init__.py"
    test_init.touch()
    generated_files["tests/__init__.py"] = str(test_init)

    # 4. requirements.txt
    reqs = generate_requirements()
    req_path = output_dir / "requirements.txt"
    with open(req_path, "w", encoding="utf-8") as f:
        f.write(reqs)
    generated_files["requirements.txt"] = str(req_path)

    dev_req_path = output_dir / "requirements-dev.txt"
    with open(dev_req_path, "w", encoding="utf-8") as f:
        f.write(generate_dev_requirements())
    generated_files["requirements-dev.txt"] = str(dev_req_path)

    # 5. Dockerfile
    dockerfile = generate_dockerfile(getattr(plan, "db_backend", "memory"))
    docker_path = output_dir / "Dockerfile"
    with open(docker_path, "w", encoding="utf-8") as f:
        f.write(dockerfile)
    generated_files["Dockerfile"] = str(docker_path)

    # 6. Terraform
    service_name = f"{plan.schema.resource_name.lower()}-api"
    tf_code = generate_terraform(
        service_name, plan.auth_enabled, getattr(plan, "db_backend", "memory")
    )
    tf_path = tf_dir / "main.tf"
    with open(tf_path, "w", encoding="utf-8") as f:
        f.write(tf_code)
    generated_files["terraform/main.tf"] = str(tf_path)

    # 7. README.md
    readme = generate_readme(plan)
    readme_path = output_dir / "README.md"
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write(readme)
    generated_files["README.md"] = str(readme_path)

    # 8. Static API reference (docs/api-reference.html)
    docs_dir = output_dir / "docs"
    docs_dir.mkdir(exist_ok=True)
    docs_html = generate_api_docs_html(plan, openapi_spec)
    docs_html_path = docs_dir / "api-reference.html"
    with open(docs_html_path, "w", encoding="utf-8") as f:
        f.write(docs_html)
    generated_files["docs/api-reference.html"] = str(docs_html_path)

    # 8b. Data-quality report (docs/data-quality.md)
    quality_md = generate_data_quality_markdown(plan)
    quality_md_path = docs_dir / "data-quality.md"
    with open(quality_md_path, "w", encoding="utf-8") as f:
        f.write(quality_md)
    generated_files["docs/data-quality.md"] = str(quality_md_path)

    # 9. TypeScript & Python Client SDKs (sdk/client.ts, sdk/client.py)
    sdk_dir = output_dir / "sdk"
    sdk_dir.mkdir(exist_ok=True)
    ts_sdk = generate_typescript_sdk(plan)
    ts_sdk_path = sdk_dir / "client.ts"
    with open(ts_sdk_path, "w", encoding="utf-8") as f:
        f.write(ts_sdk)
    generated_files["sdk/client.ts"] = str(ts_sdk_path)

    py_sdk = generate_python_sdk(plan)
    py_sdk_path = sdk_dir / "client.py"
    with open(py_sdk_path, "w", encoding="utf-8") as f:
        f.write(py_sdk)
    generated_files["sdk/client.py"] = str(py_sdk_path)

    # Connector spec: machine-readable integration contract for consumers.
    spec_path = output_dir / "integration.json"
    with open(spec_path, "w", encoding="utf-8") as f:
        json.dump(build_integration_spec(plan), f, indent=2)
    generated_files["integration.json"] = str(spec_path)

    return generated_files
