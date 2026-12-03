"""Contract templates and connector/integration specs.

A **contract template** is a named, reusable set of conventional fields
(``audit``, ``soft-delete``, ``money``, …) that can be applied to any
inferred :class:`~datapi.infer.SchemaDef` before planning — e.g.
``datapi generate --template audit --template soft-delete``.

An **integration spec** (``integration.json``) is a declarative connector
description emitted into every generated project: auth scheme,
pagination/error conventions, idempotency, and per-resource field
contracts — the machine-readable "how do I integrate" document for
consumers, SDK generators, and contract tests.
"""

import copy
from typing import Any, Dict, List, Optional

from datapi.infer import FieldDef, SchemaDef


def _f(
    name: str,
    python_type: str = "str",
    openapi_type: str = "string",
    openapi_format: Optional[str] = None,
    nullable: bool = False,
    description: str = "",
) -> Dict[str, Any]:
    return {
        "name": name,
        "python_type": python_type,
        "openapi_type": openapi_type,
        "openapi_format": openapi_format,
        "nullable": nullable,
        "description": description,
    }


# Ordered catalog of reusable contract conventions. ``fields`` are merged
# into a schema (deduplicated by name); ``conventions`` are labels carried
# into the generated integration spec.
CONTRACT_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "audit": {
        "description": "created_at/updated_at timestamps + actor fields",
        "conventions": ["audit-trail"],
        "fields": [
            _f("created_at", "datetime", "string", "date-time", description="Row creation timestamp"),
            _f("updated_at", "datetime", "string", "date-time", nullable=True, description="Last update timestamp"),
            _f("created_by", "str", "string", nullable=True, description="Actor that created the row"),
            _f("updated_by", "str", "string", nullable=True, description="Actor that last updated the row"),
        ],
    },
    "soft-delete": {
        "description": "deleted_at/deleted_by tombstones instead of hard deletes",
        "conventions": ["soft-delete"],
        "fields": [
            _f("deleted_at", "datetime", "string", "date-time", nullable=True, description="Tombstone timestamp"),
            _f("deleted_by", "str", "string", nullable=True, description="Actor that deleted the row"),
        ],
    },
    "money": {
        "description": "integer minor units + ISO 4217 currency (never floats)",
        "conventions": ["money-safe"],
        "fields": [
            _f("amount_cents", "int", "integer", "int64", description="Amount in minor units"),
            _f("currency", "str", "string", description="ISO 4217 currency code"),
        ],
    },
    "optimistic-lock": {
        "description": "version counter + etag for conflict detection",
        "conventions": ["optimistic-concurrency"],
        "fields": [
            _f("version", "int", "integer", "int64", description="Monotonic version counter"),
            _f("etag", "str", "string", nullable=True, description="Entity tag for If-Match checks"),
        ],
    },
    "external-ref": {
        "description": "external system id + provenance for synced records",
        "conventions": ["external-sync"],
        "fields": [
            _f("external_id", "str", "string", nullable=True, description="ID in the upstream system"),
            _f("source", "str", "string", nullable=True, description="Origin system name"),
        ],
    },
    "idempotent-create": {
        "description": "client-supplied request id for safe retries",
        "conventions": ["idempotent-writes"],
        "fields": [
            _f("client_request_id", "str", "string", nullable=True, description="Caller idempotency key"),
        ],
    },
}


def list_templates() -> List[str]:
    """Returns template names in catalog order."""
    return list(CONTRACT_TEMPLATES)


def get_template(name: str) -> Dict[str, Any]:
    """Returns a template spec; raises ValueError for unknown names."""
    if name not in CONTRACT_TEMPLATES:
        raise ValueError(
            f"unknown contract template '{name}' (available: {', '.join(list_templates())})"
        )
    return CONTRACT_TEMPLATES[name]


def template_field_defs(name: str) -> List[FieldDef]:
    """Builds FieldDef objects for a template's fields."""
    return [
        FieldDef(
            name=spec["name"],
            python_type=spec["python_type"],
            openapi_type=spec["openapi_type"],
            openapi_format=spec.get("openapi_format"),
            nullable=spec.get("nullable", False),
            description=spec.get("description", ""),
            non_null_count=-1,
        )
        for spec in get_template(name)["fields"]
    ]


def apply_templates(schema: SchemaDef, names: List[str]) -> SchemaDef:
    """Returns a copy of ``schema`` with template fields merged in.

    Existing fields win on name collisions; template fields are appended
    in catalog order. Unknown template names raise ValueError.
    """
    merged = copy.deepcopy(schema)
    existing = {f.name for f in merged.fields}
    conventions: set = set(getattr(merged, "_template_conventions", set()))
    for name in names:
        spec = get_template(name)  # validates
        conventions.update(spec.get("conventions", []))
        for fdef in template_field_defs(name):
            if fdef.name not in existing:
                merged.fields.append(fdef)
                existing.add(fdef.name)
    merged._template_conventions = conventions
    return merged


def _field_contract(f: FieldDef) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "name": f.name,
        "type": f.openapi_type,
        "required": not f.nullable,
    }
    if f.openapi_format:
        out["format"] = f.openapi_format
    if f.enum_values:
        out["enum"] = list(f.enum_values)
    if f.is_primary_key:
        out["primary_key"] = True
    return out


def build_integration_spec(plan: Any) -> Dict[str, Any]:
    """Builds the connector spec (``integration.json``) for an APIPlan.

    Describes auth, pagination, error, and idempotency conventions plus
    the field-level contract of every resource — the document a consumer
    or SDK generator needs to integrate without reading the OpenAPI spec.
    """
    schemas = plan.all_schemas if hasattr(plan, "all_schemas") else [plan.schema]
    auth_enabled = bool(getattr(plan, "auth_enabled", False))
    resources = []
    conventions = {"crud", "pagination", "rfc7807-errors"}
    for s in schemas:
        conventions.update(getattr(s, "_template_conventions", set()) or set())
        resources.append(
            {
                "name": s.resource_name,
                "path": f"/{s.plural_name}",
                "primary_key": s.primary_key,
                "fields": [_field_contract(f) for f in s.fields],
            }
        )
    return {
        "spec_version": "1.0",
        "title": getattr(plan, "title", "Datapi API"),
        "auth": {
            "scheme": "api-key",
            "header": "X-API-Key",
            "enabled": auth_enabled,
        },
        "pagination": {
            "styles": ["offset", "cursor"],
            "params": {"limit": "int", "offset": "int", "cursor": "opaque"},
            "response": {"items": "array", "pagination": {"total": "int"}},
        },
        "errors": {
            "format": "rfc7807",
            "fields": ["type", "title", "detail", "instance"],
        },
        "idempotency": {
            "header": "Idempotency-Key",
            "scope": "POST create",
        },
        "conventions": sorted(conventions),
        "resources": resources,
    }
