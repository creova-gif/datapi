"""
Datapi Schema Inference Engine.
Infers field types, nullability, primary keys, and enums from CSV, JSON, SQLite, and Parquet sources.
"""

import csv
from datetime import date, datetime
from decimal import Decimal
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import uuid

try:
    import duckdb as _duckdb
except ImportError:
    _duckdb = None


def _normalize_cell_value(val: Any) -> Any:
    """Normalizes native Python/Parquet values into JSON-compatible primitives."""
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


@dataclass
class ForeignKeyDef:
    field_name: str
    target_resource: str
    target_field: str


@dataclass
class FieldDef:
    name: str
    python_type: str  # 'int', 'float', 'bool', 'str', 'datetime', 'date'
    openapi_type: str  # 'integer', 'number', 'boolean', 'string'
    openapi_format: Optional[str] = None
    nullable: bool = False
    is_primary_key: bool = False
    is_filter_candidate: bool = False
    example: Any = None
    enum_values: Optional[List[str]] = None
    description: str = ""
    non_null_count: int = -1  # rows where this field was non-null; -1 = unknown


@dataclass
class SchemaDef:
    resource_name: str
    plural_name: str
    fields: List[FieldDef] = field(default_factory=list)
    primary_key: Optional[str] = None
    sample_records: List[Dict[str, Any]] = field(default_factory=list)
    foreign_keys: List[ForeignKeyDef] = field(default_factory=list)
    row_count: int = 0  # total source rows observed during inference; 0 = unknown


def _sanitize_field_name(name: str) -> str:
    cleaned = re.sub(r"[^0-9a-zA-Z_]", "_", name.strip())
    if cleaned and cleaned[0].isdigit():
        cleaned = f"f_{cleaned}"
    return cleaned.lower() or "field"


def _infer_value_type(val: Any) -> Tuple[str, str, Optional[str]]:
    """Returns (python_type, openapi_type, openapi_format)."""
    if val is None:
        return ("str", "string", None)

    if isinstance(val, bool):
        return ("bool", "boolean", None)
    if isinstance(val, int):
        return ("int", "integer", "int64")
    if isinstance(val, float):
        return ("float", "number", "float")

    s = str(val).strip()
    if s.lower() in ("true", "false", "yes", "no"):
        return ("bool", "boolean", None)

    # Integer check
    if re.fullmatch(r"[-+]?\d+", s):
        return ("int", "integer", "int64")

    # Float check
    if re.fullmatch(r"[-+]?\d*\.\d+", s):
        return ("float", "number", "float")

    # ISO Datetime check
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", s):
        return ("datetime", "string", "date-time")

    # Date check
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return ("date", "string", "date")

    # Email check
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s):
        return ("str", "string", "email")

    # UUID check
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s):
        return ("str", "string", "uuid")

    return ("str", "string", None)


def infer_schema_from_records(
    records: List[Dict[str, Any]], resource_name: str = "item"
) -> SchemaDef:
    if not records:
        raise ValueError("Cannot infer schema from empty records")

    plural_name = f"{resource_name}s" if not resource_name.endswith("s") else resource_name
    field_stats: Dict[str, Dict[str, Any]] = {}

    for row in records:
        for k, v in row.items():
            sanitized_key = _sanitize_field_name(k)
            if sanitized_key not in field_stats:
                field_stats[sanitized_key] = {
                    "original_name": k,
                    "types": set(),
                    "non_null_count": 0,
                    "values": set(),
                    "example": None,
                }
            if v is not None and str(v).strip() != "":
                norm_v = _normalize_cell_value(v)
                py_t, oapi_t, oapi_f = _infer_value_type(norm_v)
                field_stats[sanitized_key]["types"].add((py_t, oapi_t, oapi_f))
                field_stats[sanitized_key]["non_null_count"] += 1
                if len(field_stats[sanitized_key]["values"]) < 50:
                    field_stats[sanitized_key]["values"].add(str(norm_v).strip())
                if field_stats[sanitized_key]["example"] is None:
                    field_stats[sanitized_key]["example"] = norm_v

    total_rows = len(records)
    fields: List[FieldDef] = []
    pk_candidate: Optional[str] = None

    for col_name, stats in field_stats.items():
        types = stats["types"]
        nullable = stats["non_null_count"] < total_rows

        if ("float", "number", "float") in types:
            py_type, oapi_type, oapi_fmt = "float", "number", "float"
        elif ("int", "integer", "int64") in types and not any(t[0] in ("str", "float") for t in types):
            py_type, oapi_type, oapi_fmt = "int", "integer", "int64"
        elif ("bool", "boolean", None) in types and len(types) == 1:
            py_type, oapi_type, oapi_fmt = "bool", "boolean", None
        elif any(t[2] == "date-time" for t in types) and not any(t[0] in ("int", "float") for t in types):
            py_type, oapi_type, oapi_fmt = "datetime", "string", "date-time"
        elif any(t[2] == "date" for t in types) and not any(t[0] in ("int", "float") for t in types):
            py_type, oapi_type, oapi_fmt = "date", "string", "date"
        else:
            py_type, oapi_type, oapi_fmt = "str", "string", None
            if len(types) == 1:
                only_fmt = next(iter(types))[2]
                if only_fmt in ("email", "uuid"):
                    oapi_fmt = only_fmt

        # Detect Primary Key
        is_pk = False
        if col_name in ("id", f"{resource_name.lower()}_id", "uuid", "pk"):
            is_pk = True
            pk_candidate = col_name

        # Detect Enums: small set of distinct values relative to dataset
        enum_values = None
        unique_vals = list(stats["values"])
        if py_type == "str" and 1 < len(unique_vals) <= 6 and total_rows >= 10:
            enum_values = sorted(unique_vals)

        # Detect filter candidate
        is_filter = is_pk or enum_values is not None or "status" in col_name or "category" in col_name or "type" in col_name

        fields.append(
            FieldDef(
                name=col_name,
                python_type=py_type,
                openapi_type=oapi_type,
                openapi_format=oapi_fmt,
                nullable=nullable,
                is_primary_key=is_pk,
                is_filter_candidate=is_filter,
                example=stats["example"],
                enum_values=enum_values,
                description=f"{col_name.replace('_', ' ').capitalize()} field",
                non_null_count=stats["non_null_count"],
            )
        )

    # If no explicit PK found, pick the first unique or first column
    if not pk_candidate:
        for f in fields:
            if f.name.endswith("_id") or f.name == "id":
                f.is_primary_key = True
                pk_candidate = f.name
                break
        if not pk_candidate and fields:
            fields[0].is_primary_key = True
            pk_candidate = fields[0].name

    return SchemaDef(
        resource_name=resource_name,
        plural_name=plural_name,
        fields=fields,
        primary_key=pk_candidate,
        sample_records=records[:100],  # keep first 100 as seed
        row_count=total_rows,
    )


def infer_from_file(file_path: Union[str, Path], resource_name: Optional[str] = None) -> SchemaDef:
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Source file not found: {path}")

    res_name = resource_name or path.stem.rstrip("s").lower()

    if path.suffix.lower() == ".csv":
        with open(path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            records = [row for row in reader]
        return infer_schema_from_records(records, resource_name=res_name)

    elif path.suffix.lower() == ".json":
        with open(path, mode="r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                # Check if it has a list inside
                for k, v in data.items():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        data = v
                        res_name = resource_name or k.rstrip("s").lower()
                        break
                else:
                    data = [data]
            if not isinstance(data, list):
                raise ValueError("JSON data must be a list of objects or contain one")
        return infer_schema_from_records(data, resource_name=res_name)

    elif path.suffix.lower() in (".sqlite", ".db", ".sqlite3"):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")
        tables = [r[0] for r in cur.fetchall()]
        if not tables:
            conn.close()
            raise ValueError(f"No tables found in SQLite database {path}")
        target_table = tables[0]
        escaped_table = str(target_table).replace('"', '""')
        cur.execute(f'SELECT * FROM "{escaped_table}" LIMIT 100')
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return infer_schema_from_records(rows, resource_name=resource_name or target_table.rstrip("s").lower())

    elif path.suffix.lower() == ".parquet":
        if _duckdb is None:
            raise RuntimeError(
                "Parquet ingestion requires the optional 'duckdb' extra: pip install 'datapi[analytics]'"
            )
        con = _duckdb.connect(":memory:")
        try:
            res = con.execute("SELECT * FROM read_parquet(?) LIMIT 1000", [str(path)])
            cols = [d[0] for d in res.description]
            rows = [
                {col: _normalize_cell_value(val) for col, val in zip(cols, row)}
                for row in res.fetchall()
            ]
        finally:
            con.close()
        return infer_schema_from_records(rows, resource_name=res_name)

    else:
        raise ValueError(f"Unsupported file extension: {path.suffix}")


# SQLite declared-type → (python_type, openapi_type, openapi_format).
# Used for tables with no sampleable rows and as a NOT NULL refinement.
_SQLITE_TYPE_MAP = {
    "INT": ("int", "integer", "int64"),
    "INTEGER": ("int", "integer", "int64"),
    "BIGINT": ("int", "integer", "int64"),
    "SMALLINT": ("int", "integer", "int64"),
    "TINYINT": ("int", "integer", "int64"),
    "MEDIUMINT": ("int", "integer", "int64"),
    "REAL": ("float", "number", "float"),
    "FLOAT": ("float", "number", "float"),
    "DOUBLE": ("float", "number", "float"),
    "NUMERIC": ("float", "number", "float"),
    "DECIMAL": ("float", "number", "float"),
    "BOOLEAN": ("bool", "boolean", None),
    "BOOL": ("bool", "boolean", None),
    "DATE": ("date", "string", "date"),
    "DATETIME": ("datetime", "string", "date-time"),
    "TIMESTAMP": ("datetime", "string", "date-time"),
}


def resolve_db_uri(value: Union[str, Path]) -> Path:
    """Resolves a `--data` value that may be a database URI.

    Supports `sqlite:///abs/path.db`, `sqlite://rel/path.db`, and `sqlite:path.db`.
    Plain filesystem paths pass through unchanged. PostgreSQL/MySQL URIs are
    rejected explicitly until wire-protocol adapters land.
    """
    s = str(value)
    for scheme in ("postgresql", "postgres", "mysql", "mariadb"):
        if s.lower().startswith(f"{scheme}://") or s.lower().startswith(f"{scheme}:"):
            raise ValueError(
                f"{scheme.upper()} introspection is not yet supported; "
                "only sqlite:// URIs and file paths are implemented"
            )
    if s.lower().startswith("sqlite://"):
        s = s[len("sqlite://"):]
    elif s.lower().startswith("sqlite:"):
        s = s[len("sqlite:"):]
    while s.startswith("//"):
        s = s[1:]
    return Path(s)


def _sqlite_declared_type(decltype: str) -> Tuple[str, str, Optional[str]]:
    token = (decltype or "").strip().upper()
    for key, mapped in _SQLITE_TYPE_MAP.items():
        if token.startswith(key):
            return mapped
    return ("str", "string", None)


def _fields_from_declared_columns(
    columns: List[Tuple], resource_name: str
) -> Tuple[List[FieldDef], Optional[str], Dict[str, bool]]:
    """Builds FieldDefs purely from PRAGMA table_info rows (empty-table fallback).

    Returns (fields, primary_key, notnull_by_field).
    """
    fields: List[FieldDef] = []
    pk_candidate: Optional[str] = None
    notnull_by_field: Dict[str, bool] = {}
    for _cid, name, decltype, notnull, _dflt, pk in columns:
        fname = _sanitize_field_name(name)
        py_t, oapi_t, oapi_fmt = _sqlite_declared_type(decltype)
        is_pk = pk > 0
        if is_pk and pk_candidate is None:
            pk_candidate = fname
        is_filter = is_pk or "status" in fname or "category" in fname or "type" in fname
        fields.append(
            FieldDef(
                name=fname,
                python_type=py_t,
                openapi_type=oapi_t,
                openapi_format=oapi_fmt,
                nullable=not notnull,
                is_primary_key=is_pk,
                is_filter_candidate=is_filter,
                description=f"{fname.replace('_', ' ').capitalize()} field",
                non_null_count=0,
            )
        )
        notnull_by_field[fname] = bool(notnull)
    if not pk_candidate and fields:
        fields[0].is_primary_key = True
        pk_candidate = fields[0].name
    return fields, pk_candidate, notnull_by_field


def introspect_sqlite(source: Union[str, Path]) -> List[SchemaDef]:
    """Live introspection of a SQLite database.

    Enumerates every user table and returns one SchemaDef per table, using
    declared constraints (PRAGMA table_info / foreign_key_list) for primary
    keys, foreign keys, and nullability, COUNT(*) for row_count, and up to
    1000 sampled rows per table for value-level type/enum inference.
    """
    path = resolve_db_uri(source)
    if not path.exists():
        raise FileNotFoundError(f"SQLite database not found: {path}")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    tables = [r[0] for r in cur.fetchall()]
    if not tables:
        conn.close()
        raise ValueError(f"No tables found in SQLite database {path}")

    schemas: List[SchemaDef] = []
    for table in tables:
        esc = str(table).replace('"', '""')
        resource_name = str(table).rstrip("s").lower()
        cur.execute(f'PRAGMA table_info("{esc}")')
        columns = cur.fetchall()
        cur.execute(f'SELECT COUNT(*) FROM "{esc}"')
        row_count = int(cur.fetchone()[0])
        cur.execute(f'SELECT * FROM "{esc}" LIMIT 1000')
        rows = [dict(r) for r in cur.fetchall()]

        col_notnull = {
            _sanitize_field_name(c[1]): bool(c[3]) for c in columns
        }
        pk_fields = {
            _sanitize_field_name(c[1]) for c in columns if c[5] > 0
        }

        if rows:
            schema = infer_schema_from_records(rows, resource_name=resource_name)
            # Declared NOT NULL is authoritative over sample observation.
            for f in schema.fields:
                if col_notnull.get(f.name):
                    f.nullable = False
            # Declared PK overrides name-heuristic PK detection.
            if pk_fields:
                pk_candidate = None
                for f in schema.fields:
                    f.is_primary_key = f.name in pk_fields
                    if f.name in pk_fields and pk_candidate is None:
                        pk_candidate = f.name
                schema.primary_key = pk_candidate or schema.primary_key
        else:
            fields, pk_candidate, _ = _fields_from_declared_columns(
                columns, resource_name
            )
            schema = SchemaDef(
                resource_name=resource_name,
                plural_name=(
                    f"{resource_name}s"
                    if not resource_name.endswith("s")
                    else resource_name
                ),
                fields=fields,
                primary_key=pk_candidate,
                sample_records=[],
            )

        cur.execute(f'PRAGMA foreign_key_list("{esc}")')
        for _id, _seq, ref_table, from_col, to_col, *_ in cur.fetchall():
            if not from_col:
                continue
            target_resource = str(ref_table).rstrip("s").lower()
            target_field = (
                _sanitize_field_name(to_col) if to_col else "id"
            )
            fk = ForeignKeyDef(
                field_name=_sanitize_field_name(from_col),
                target_resource=target_resource,
                target_field=target_field,
            )
            if not any(
                x.field_name == fk.field_name
                and x.target_resource == fk.target_resource
                for x in schema.foreign_keys
            ):
                schema.foreign_keys.append(fk)

        schema.row_count = row_count
        schemas.append(schema)

    conn.close()
    return infer_multi_table_relationships(schemas)


def infer_multi_table_relationships(schemas: List[SchemaDef]) -> List[SchemaDef]:
    """
    Infers foreign key relationships across multiple schemas.
    If schema A has a field matching <target_singular>_id or <target_singular>Id
    and schema B has resource name <target_singular> with PK id or <target_singular>_id,
    establishes a foreign key relationship.
    """
    for schema_a in schemas:
        for f in schema_a.fields:
            target_singular = None
            f_lower = f.name.lower()
            if f_lower.endswith("_id") and len(f_lower) > 3:
                target_singular = f_lower[:-3]
            elif f.name.endswith("Id") and len(f.name) > 2:
                target_singular = f.name[:-2].lower()
            elif f_lower.endswith("id") and len(f_lower) > 2 and f_lower != "uuid":
                target_singular = f_lower[:-2]

            if not target_singular:
                continue

            for schema_b in schemas:
                if schema_b is schema_a:
                    continue

                b_res = schema_b.resource_name.lower()
                b_plural = schema_b.plural_name.lower()
                matches_res = (
                    b_res == target_singular
                    or b_res.rstrip("s") == target_singular.rstrip("s")
                    or b_plural == f"{target_singular}s"
                    or b_plural == target_singular
                )
                if not matches_res:
                    continue

                target_field = None
                valid_pk_names = {
                    "id",
                    f"{target_singular}_id",
                    f"{schema_b.resource_name.lower()}_id",
                    f"{target_singular}id",
                    f"{schema_b.resource_name.lower()}id",
                }

                if schema_b.primary_key and schema_b.primary_key.lower() in valid_pk_names:
                    target_field = schema_b.primary_key
                else:
                    for f_b in schema_b.fields:
                        if f_b.name.lower() in valid_pk_names:
                            target_field = f_b.name
                            if f_b.is_primary_key:
                                break

                if target_field:
                    if not any(
                        fk.field_name == f.name and fk.target_resource == schema_b.resource_name
                        for fk in schema_a.foreign_keys
                    ):
                        schema_a.foreign_keys.append(
                            ForeignKeyDef(
                                field_name=f.name,
                                target_resource=schema_b.resource_name,
                                target_field=target_field,
                            )
                        )
                    break

    return schemas


def infer_from_directory(dir_path: Union[str, Path]) -> List[SchemaDef]:
    """
    Scans a directory for .csv, .json, and .sqlite tables, infers their schemas,
    and links multi-table foreign key relationships.
    """
    path = Path(dir_path)
    if not path.exists() or not path.is_dir():
        raise FileNotFoundError(f"Directory not found: {path}")

    schemas: List[SchemaDef] = []
    files = sorted(path.iterdir(), key=lambda p: p.name.lower())

    for f in files:
        if not f.is_file() or f.name.startswith("."):
            continue
        ext = f.suffix.lower()
        if ext == ".parquet":
            try:
                schemas.append(infer_from_file(f))
            except RuntimeError:
                raise
            except Exception:
                pass
        elif ext in (".csv", ".json"):
            try:
                schemas.append(infer_from_file(f))
            except Exception:
                pass
        elif ext in (".sqlite", ".sqlite3", ".db"):
            try:
                schemas.extend(introspect_sqlite(f))
            except Exception:
                pass

    return infer_multi_table_relationships(schemas)

