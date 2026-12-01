"""
Datapi OpenAPI Import Module.
Reverse direction of the generator: derives SchemaDef resources from an
OpenAPI 3.x document so `datapi generate --openapi spec.json` can emit a
working CRUD service that mirrors the spec's resources.

Scope: path items contribute their request/response schemas; each distinct
resource path becomes one SchemaDef. Custom non-CRUD operations are not
reproduced — the generated service exposes the standard Datapi CRUD
surface for every resource found in the spec.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from datapi.infer import (
    FieldDef,
    SchemaDef,
    _sanitize_field_name,
    infer_multi_table_relationships,
)

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    yaml = None
    YAML_AVAILABLE = False

_VERSION_SEGMENT_RE = re.compile(r"^v\d+$", re.IGNORECASE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def load_openapi_spec(path: Union[str, Path]) -> Dict[str, Any]:
    """Loads an OpenAPI document from a .json, .yaml, or .yml file."""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == ".json":
        spec = json.loads(p.read_text(encoding="utf-8"))
    elif suffix in (".yaml", ".yml"):
        if not YAML_AVAILABLE:
            raise ValueError(
                "YAML OpenAPI specs require PyYAML: pip install pyyaml, "
                "or export the spec as JSON (.json) which needs no extra."
            )
        spec = yaml.safe_load(p.read_text(encoding="utf-8"))
    else:
        raise ValueError(
            f"Unsupported OpenAPI spec format '{suffix}'. Use .json, .yaml, or .yml."
        )
    if not isinstance(spec, dict) or "paths" not in spec:
        raise ValueError(f"'{p}' does not look like an OpenAPI document (missing 'paths').")
    return spec


def _resolve_ref(spec: Dict[str, Any], node: Any) -> Any:
    """Resolves a local '#/...' $ref; returns the node unchanged otherwise."""
    if not isinstance(node, dict) or "$ref" not in node:
        return node
    ref = node["$ref"]
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    current: Any = spec
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or part not in current:
            return node
        current = current[part]
    return current


def _spec_field_name(raw: str) -> str:
    """camelCase/PascalCase → snake_case, then the standard sanitizer."""
    snake = _CAMEL_BOUNDARY_RE.sub("_", raw.strip()).replace("-", "_").replace(" ", "_")
    return _sanitize_field_name(snake.lower())


def _schema_field_type(prop: Dict[str, Any]) -> Tuple[str, str, Optional[str]]:
    """Maps an OpenAPI schema property to (python_type, openapi_type, format)."""
    raw_type = prop.get("type")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), raw_type[0] if raw_type else None)
    fmt = prop.get("format")
    if raw_type == "integer":
        return ("int", "integer", "int64")
    if raw_type == "number":
        return ("float", "number", fmt if fmt in ("float", "double") else "float")
    if raw_type == "boolean":
        return ("bool", "boolean", None)
    if raw_type == "string":
        if fmt == "date-time":
            return ("datetime", "string", "date-time")
        if fmt == "date":
            return ("date", "string", "date")
        if fmt in ("uuid", "email"):
            return ("str", "string", fmt)
        return ("str", "string", None)
    # object, array, missing, or anything else degrades to a plain string.
    return ("str", "string", None)


def _is_nullable(prop: Dict[str, Any], required: List[str], name: str) -> bool:
    raw_type = prop.get("type")
    if isinstance(raw_type, list) and "null" in raw_type:
        return True
    if prop.get("nullable") is True:
        return True
    return name not in required


def _fields_from_schema_obj(
    spec: Dict[str, Any], schema_obj: Dict[str, Any]
) -> List[FieldDef]:
    properties = schema_obj.get("properties")
    if not isinstance(properties, dict):
        return []
    required = schema_obj.get("required") or []
    fields: List[FieldDef] = []
    for raw_name, raw_prop in properties.items():
        prop = _resolve_ref(spec, raw_prop)
        if not isinstance(prop, dict):
            prop = {}
        name = _spec_field_name(str(raw_name))
        py_t, oa_t, oa_f = _schema_field_type(prop)
        enum = prop.get("enum")
        fields.append(
            FieldDef(
                name=name,
                python_type=py_t,
                openapi_type=oa_t,
                openapi_format=oa_f,
                nullable=_is_nullable(prop, required, str(raw_name)),
                example=prop.get("example"),
                enum_values=[str(v) for v in enum] if isinstance(enum, list) else None,
                description=str(prop.get("description", "")),
            )
        )
    return fields


def _resource_name_from_path(path: str) -> Optional[str]:
    """First meaningful path segment → singular resource name."""
    segments = [s for s in str(path).split("/") if s]
    for seg in segments:
        if seg.startswith("{") or _VERSION_SEGMENT_RE.match(seg):
            continue
        name = _sanitize_field_name(re.sub(r"[^0-9a-zA-Z]+", "_", seg)).lower()
        if name in ("api", "v1", "rest"):
            continue
        if name.endswith("ies") and len(name) > 3:
            name = name[:-3] + "y"
        elif name.endswith("es") and len(name) > 2:
            name = name[:-2]
        elif name.endswith("s") and len(name) > 1:
            name = name[:-1]
        return name or None
    return None


def _operation_schemas(op: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Candidate schema objects for one operation, request body first."""
    candidates: List[Dict[str, Any]] = []
    request_body = op.get("requestBody")
    if isinstance(request_body, dict):
        for media in (request_body.get("content") or {}).values():
            if isinstance(media, dict) and media.get("schema") is not None:
                candidates.append(media["schema"])
    for status, response in (op.get("responses") or {}).items():
        if not isinstance(response, dict):
            continue
        for media in (response.get("content") or {}).values():
            if isinstance(media, dict) and media.get("schema") is not None:
                candidates.append(media["schema"])
    return candidates


_WRITE_METHODS = ("post", "put", "patch")


def schemas_from_spec(spec: Dict[str, Any]) -> List[SchemaDef]:
    """Derives one SchemaDef per resource path in an OpenAPI document.

    For each resource, the first object schema found wins, preferring write
    operations (POST/PUT/PATCH request bodies) so payloads beat read models.
    Cross-resource `<name>_id` foreign keys are inferred afterwards via the
    standard multi-table relationship pass.
    """
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return []

    # resource name -> ordered candidate schema objects (write ops first)
    chosen: Dict[str, List[Dict[str, Any]]] = {}
    fallback: Dict[str, List[Dict[str, Any]]] = {}
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        resource = _resource_name_from_path(path)
        if not resource:
            continue
        for method, op in item.items():
            if method.lower() not in (
                "get", "post", "put", "patch", "delete", "head", "options"
            ) or not isinstance(op, dict):
                continue
            for candidate in _operation_schemas(op):
                resolved = _resolve_ref(spec, candidate)
                if not isinstance(resolved, dict):
                    continue
                resolved_type = resolved.get("type")
                has_props = isinstance(resolved.get("properties"), dict)
                if not has_props and resolved_type != "object":
                    continue
                if method.lower() in _WRITE_METHODS:
                    chosen.setdefault(resource, []).append(resolved)
                else:
                    fallback.setdefault(resource, []).append(resolved)
                break

    def _find_pk(fields: List[FieldDef], resource: str) -> Optional[FieldDef]:
        return next(
            (f for f in fields if f.name == "id" or f.name == f"{resource}_id"),
            None,
        )

    schemas: List[SchemaDef] = []
    for resource in sorted(set(chosen) | set(fallback)):
        candidates = (chosen.get(resource) or []) + (fallback.get(resource) or [])
        fields = _fields_from_schema_obj(spec, candidates[0])
        if not fields:
            continue
        pk_field = _find_pk(fields, resource)
        if pk_field is None:
            # The chosen (usually write) schema may omit the identifier that
            # read models carry — pull it across so /{id} routes stay usable.
            existing = {f.name for f in fields}
            for other in candidates[1:]:
                for f in _fields_from_schema_obj(spec, other):
                    if f.name in existing:
                        continue
                    if f.name == "id" or f.name == f"{resource}_id":
                        fields.insert(0, f)
                        pk_field = f
                        break
                if pk_field is not None:
                    break
        if pk_field is not None:
            pk_field.is_primary_key = True
        plural = f"{resource}s" if not resource.endswith("s") else resource
        schemas.append(
            SchemaDef(
                resource_name=resource,
                plural_name=plural,
                fields=fields,
                primary_key=pk_field.name if pk_field else None,
                foreign_keys=[],
            )
        )

    if len(schemas) > 1:
        schemas = infer_multi_table_relationships(schemas)
    return schemas


def schemas_from_openapi_file(path: Union[str, Path]) -> List[SchemaDef]:
    """Loads a spec file and derives SchemaDefs; raises ValueError on bad input."""
    return schemas_from_spec(load_openapi_spec(path))
