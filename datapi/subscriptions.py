"""
Drift-watch subscriptions for the ``datapi serve`` control plane.

A subscription binds a GitHub repository to a server-local data source and
a stored baseline schema::

    {"subscriptions": [
        {"id": "acme-widgets", "tenant_id": "acme",
         "repo": "acme/widgets-api", "name": "widgets",
         "baseline": "/srv/baselines/widgets.v1.json",
         "data": "/srv/data/widgets.csv",
         "consumer_dir": "/srv/consumers/web",
         "update_baseline": false}
    ]}

When a verified ``push`` webhook arrives for ``repo``, the control plane
enqueues a ``kind: "drift"`` job that re-infers ``data`` and diffs it
against ``baseline`` (a ``SchemaDef`` JSON written by
:func:`schema_to_dict`). The job writes ``drift_report.json``,
``pr_body.md``, and consumer patch files under the job's artifact dir.

``last_sha`` records the last processed head commit so webhook retries
do not enqueue duplicate jobs. ``update_baseline: true`` rewrites the
baseline file after a successful diff — opt-in because auto-advancing
the baseline defeats drift detection.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from datapi.infer import FieldDef, ForeignKeyDef, SchemaDef


def schema_to_dict(schema: SchemaDef) -> Dict[str, Any]:
    """Serializes a SchemaDef to a compact baseline-friendly dict."""
    return {
        "resource_name": schema.resource_name,
        "plural_name": schema.plural_name,
        "primary_key": schema.primary_key,
        "row_count": schema.row_count,
        "fields": [
            {
                "name": f.name,
                "python_type": f.python_type,
                "openapi_type": f.openapi_type,
                "openapi_format": f.openapi_format,
                "nullable": f.nullable,
                "is_primary_key": f.is_primary_key,
                "is_filter_candidate": f.is_filter_candidate,
                "example": f.example,
                "enum_values": f.enum_values,
                "description": f.description,
            }
            for f in schema.fields
        ],
        "foreign_keys": [
            {"field_name": fk.field_name, "target_resource": fk.target_resource,
             "target_field": fk.target_field}
            for fk in schema.foreign_keys
        ],
    }


def schema_from_dict(data: Dict[str, Any]) -> SchemaDef:
    """Loads a baseline dict back into a SchemaDef."""
    fields = [
        FieldDef(
            name=f["name"],
            python_type=f.get("python_type", "str"),
            openapi_type=f.get("openapi_type", "string"),
            openapi_format=f.get("openapi_format"),
            nullable=bool(f.get("nullable", False)),
            is_primary_key=bool(f.get("is_primary_key", False)),
            is_filter_candidate=bool(f.get("is_filter_candidate", False)),
            example=f.get("example"),
            enum_values=f.get("enum_values"),
            description=f.get("description", ""),
        )
        for f in data.get("fields") or []
    ]
    fks = [
        ForeignKeyDef(
            field_name=fk.get("field_name", ""),
            target_resource=fk.get("target_resource", ""),
            target_field=fk.get("target_field", ""),
        )
        for fk in data.get("foreign_keys") or []
    ]
    return SchemaDef(
        resource_name=data.get("resource_name", "resource"),
        plural_name=data.get("plural_name", "resources"),
        fields=fields,
        primary_key=data.get("primary_key"),
        foreign_keys=fks,
        row_count=int(data.get("row_count") or 0),
    )


class SubscriptionStore:
    """JSON-file-backed registry of drift-watch subscriptions.

    Shape::

        {"subscriptions": [{"id", "repo", "baseline", "data",
                            "tenant_id"?, "name"?, "consumer_dir"?,
                            "update_baseline"?, "last_sha"?}]}
    """

    def __init__(self, path: Optional[Path] = None, subscriptions: Optional[List[Dict[str, Any]]] = None):
        self._path = Path(path) if path else None
        self._subs = list(subscriptions or [])
        if path is not None and Path(path).exists():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            subs = raw.get("subscriptions")
            if not isinstance(subs, list):
                raise ValueError("subscriptions file must contain a 'subscriptions' list")
            self._subs = subs
        for sub in self._subs:
            self._validate(sub)

    @staticmethod
    def _validate(sub: Dict[str, Any]) -> None:
        for field_name in ("id", "repo", "baseline", "data"):
            if not sub.get(field_name):
                raise ValueError(f"subscription missing required field '{field_name}'")
        if "/" not in str(sub["repo"]):
            raise ValueError(f"subscription '{sub.get('id')}' repo must be 'owner/name'")
        if sub.get("auto_pr"):
            consumer_repo = sub.get("consumer_repo")
            if not consumer_repo or "/" not in str(consumer_repo):
                raise ValueError(
                    f"subscription '{sub.get('id')}' auto_pr requires 'consumer_repo' as 'owner/name'"
                )
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(sub["id"])):
            raise ValueError("subscription id must match [A-Za-z0-9_-]{1,64}")

    @classmethod
    def load(cls, path: Path) -> "SubscriptionStore":
        return cls(path=path)

    def for_repo(self, repo: str) -> List[Dict[str, Any]]:
        return [s for s in self._subs if s.get("repo") == repo]

    def all(self) -> List[Dict[str, Any]]:
        return list(self._subs)

    def get(self, sub_id: str) -> Optional[Dict[str, Any]]:
        for sub in self._subs:
            if sub.get("id") == sub_id:
                return sub
        return None

    def upsert(self, sub: Dict[str, Any]) -> Dict[str, Any]:
        """Creates or replaces a subscription by ``id``; persists."""
        self._validate(sub)
        for i, existing in enumerate(self._subs):
            if existing.get("id") == sub["id"]:
                merged = dict(existing)
                merged.update(sub)
                self._subs[i] = merged
                self._persist()
                return merged
        self._subs.append(dict(sub))
        self._persist()
        return sub

    def remove(self, sub_id: str) -> bool:
        before = len(self._subs)
        self._subs = [s for s in self._subs if s.get("id") != sub_id]
        if len(self._subs) == before:
            return False
        self._persist()
        return True

    def mark_processed(self, sub_id: str, sha: str) -> None:
        for sub in self._subs:
            if sub.get("id") == sub_id:
                sub["last_sha"] = sha
                break
        self._persist()

    def is_processed(self, sub: Dict[str, Any], sha: str) -> bool:
        return bool(sha) and sub.get("last_sha") == sha

    def _persist(self) -> None:
        if self._path is None:
            return
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(
            json.dumps({"subscriptions": self._subs}, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self._path)

    def __len__(self) -> int:
        return len(self._subs)
