"""Remediation handoff spec: the datapi -> SelfHeal product boundary.

Datapi owns contract/lifecycle *intelligence*: it detects schema drift,
diffs contracts, maps consumer blast radius, and stages verified patches.
SelfHeal owns *runtime* remediation. The handoff between them is this
normalized ``remediation_handoff.json`` document — emitted by drift jobs
(``datapi serve``) and by ``datapi heal --handoff`` — describing exactly
what broke, who consumes it, and what was already done, so a remediation
service can act without re-deriving any of it.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def _change_type(c: Any) -> str:
    return c.change_type.value if hasattr(c.change_type, "value") else str(c.change_type)


def _severity(c: Any) -> str:
    return c.severity.value if hasattr(c.severity, "value") else str(c.severity)


def build_remediation_handoff(
    diff: Any,
    *,
    contract_name: Optional[str] = None,
    repo: Optional[str] = None,
    head_sha: Optional[str] = None,
    affected_files: Optional[List[str]] = None,
    patch_count: int = 0,
    pull_request: Optional[Dict[str, Any]] = None,
    contract_versions: Optional[int] = None,
) -> Dict[str, Any]:
    """Builds a normalized remediation handoff from a SchemaDiff.

    ``diff`` is any object with ``.changes`` (each having
    ``field_name``/``change_type``/``severity``/``description`` and
    optional ``old_value``/``new_value``), ``.has_breaking_changes``,
    ``.breaking_changes``, ``.non_breaking_changes``, and
    ``.new_resource`` — i.e. ``datapi.diff.SchemaDiff``.
    """
    changes: List[Dict[str, Any]] = []
    change_types: Dict[str, int] = {}
    for c in diff.changes:
        ct = _change_type(c)
        change_types[ct] = change_types.get(ct, 0) + 1
        entry: Dict[str, Any] = {
            "field": c.field_name,
            "change_type": ct,
            "severity": _severity(c),
            "description": c.description,
        }
        if getattr(c, "old_value", None) is not None:
            entry["old_value"] = c.old_value
        if getattr(c, "new_value", None) is not None:
            entry["new_value"] = c.new_value
        changes.append(entry)

    breaking = len(diff.breaking_changes)
    non_breaking = len(diff.non_breaking_changes)
    has_breaking = bool(diff.has_breaking_changes)

    if has_breaking:
        actions = [
            "triage-breaking-changes",
            "review-or-merge-consumer-patches",
            "verify-with-contract-tests",
            "update-consumer-baselines",
        ]
    elif changes:
        actions = ["monitor", "no-remediation-required"]
    else:
        actions = ["no-op"]

    return {
        "spec_version": "1.0",
        "kind": "schema-drift-remediation",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "contract": {
            "name": contract_name,
            "repo": repo,
            "head_sha": head_sha,
            "resource": getattr(diff, "new_resource", None),
            "known_versions": contract_versions,
        },
        "summary": {
            "has_breaking_changes": has_breaking,
            "breaking": breaking,
            "non_breaking": non_breaking,
            "total_changes": len(changes),
            "change_types": change_types,
        },
        "changes": changes,
        "consumers": {
            "affected_files": sorted(affected_files or []),
            "patch_count": patch_count,
        },
        "remediation": {
            "pull_request": pull_request,
            "recommended_actions": actions,
        },
        "boundary": {
            "detected_by": "datapi",
            "owns": ["contract-diff", "consumer-impact", "patch-staging", "contract-tests"],
            "delegates": ["runtime-remediation"],
        },
    }
