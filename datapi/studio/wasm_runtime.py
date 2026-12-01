"""
Datapi Studio in-browser runtime (Pyodide WASM).

A zero-dependency, stdlib-only Python implementation of the generated
Datapi service contract, executed inside the browser by Pyodide. Studio
calls ``configure(spec_json)`` with a service descriptor and then
``handle_request(method, path, body_json)`` per simulated HTTP call;
both cross the JS boundary as plain strings.

This is a semantic runtime, not the generated FastAPI app verbatim —
FastAPI/Pydantic cannot run under Pyodide — but it mirrors the emitted
REST surface: ``/healthz``, collection routes with cursor/offset
pagination and ``q`` filtering, item routes, RFC 7807 ``problem+json``
errors, POST/PATCH/DELETE writes, and ``/{plural}/analytics/summary``.
"""

import base64
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

PROBLEM_BASE = "https://errors.datapi.dev/problem"

_STATE: Dict[str, Any] = {"configured": False}

_TYPE_COERCERS = {
    "int": int,
    "integer": int,
    "float": float,
    "number": float,
    "bool": lambda v: v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes"),
    "boolean": lambda v: v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes"),
}


def _coerce_value(field_type: str, value: Any) -> Any:
    coercer = _TYPE_COERCERS.get(str(field_type).lower())
    if coercer is None or value is None:
        return value
    try:
        return coercer(value)
    except (TypeError, ValueError):
        return value


def _problem(status: int, title: str, detail: str, instance: str,
             problem_type: str = "", invalid_params: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "type": f"{PROBLEM_BASE}/{problem_type or title.lower().replace(' ', '-')}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
    }
    if invalid_params:
        body["invalid_params"] = invalid_params
    return body


def configure(spec_json: str) -> str:
    """Loads a service descriptor; returns 'ok'."""
    spec = json.loads(spec_json)
    records = spec.get("records") or []
    pk = spec.get("pk") or "id"
    fields = {f["name"]: f.get("type", "str") for f in spec.get("fields") or []}
    db: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        row = {k: _coerce_value(fields.get(k, "str"), v) for k, v in rec.items()}
        if row.get(pk) in (None, ""):
            row[pk] = uuid.uuid4().hex[:12]
        row[pk] = _coerce_value(fields.get(pk, "str"), row[pk])
        db[str(row[pk])] = row
    _STATE.clear()
    _STATE.update({
        "configured": True,
        "service": spec.get("service") or "datapi-service",
        "plural": spec.get("plural") or "records",
        "pk": pk,
        "fields": fields,
        "db": db,
        "numeric_field": spec.get("numeric_field"),
        "category_field": spec.get("category_field"),
        "dataset_source": spec.get("dataset_source") or "in-memory",
    })
    return "ok"


def _rows() -> List[Dict[str, Any]]:
    return list(_STATE["db"].values())


def _envelope(status: int, content_type: str, body: Any) -> str:
    return json.dumps({"status": status, "content_type": content_type, "body": body})


def _list_response(query: Dict[str, List[str]], endpoint: str) -> Tuple[int, Any]:
    items = _rows()
    q = (query.get("q") or [None])[0]
    if q:
        needle = q.lower()
        items = [r for r in items if any(needle in str(v).lower() for v in r.values())]

    limit_raw = (query.get("limit") or ["20"])[0]
    try:
        limit = max(1, min(int(limit_raw), 100))
    except (TypeError, ValueError):
        limit = 20

    cursor = (query.get("cursor") or [None])[0]
    if cursor is not None:
        try:
            token = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            target_id = token.get("id")
        except Exception:
            return 422, _problem(
                422, "Unprocessable Entity",
                f"The pagination cursor token '{cursor}' is malformed or invalid base64",
                endpoint, "invalid-cursor",
                [{"name": "cursor", "reason": "Cursor must be an opaque base64-encoded JSON keyset token"}],
            )
        start = 0
        if target_id is not None:
            for i, row in enumerate(items):
                if str(row.get(_STATE["pk"])) == str(target_id):
                    start = i + 1
                    break
    else:
        try:
            start = max(0, int((query.get("offset") or ["0"])[0]))
        except (TypeError, ValueError):
            start = 0

    page = items[start:start + limit]
    next_cursor = None
    if start + limit < len(items) and page:
        next_cursor = base64.urlsafe_b64encode(
            json.dumps({"id": page[-1].get(_STATE["pk"])}).encode()
        ).decode().rstrip("=")
    return 200, {
        "items": page,
        "next_cursor": next_cursor,
        "prev_cursor": cursor,
        "has_more": next_cursor is not None,
        "limit": limit,
        "total_records": len(items),
    }


def _analytics(endpoint: str) -> Tuple[int, Any]:
    rows = _rows()
    pk = _STATE["pk"]
    numeric_field = _STATE["numeric_field"] or next(
        (n for n, t in _STATE["fields"].items() if t in ("float", "number") and n != pk), None
    )
    category_field = _STATE["category_field"] or next(
        (n for n in _STATE["fields"] if n.lower() in ("plan_tier", "plan", "tier", "status", "category")), None
    ) or next((n for n, t in _STATE["fields"].items() if t == "str" and n != pk), None)

    metrics: Dict[str, Any] = {"total_records": len(rows)}
    if numeric_field:
        vals = []
        for r in rows:
            try:
                vals.append(float(r.get(numeric_field)))
            except (TypeError, ValueError):
                continue
        if vals:
            metrics[f"avg_{numeric_field}"] = round(sum(vals) / len(vals), 2)
    if category_field:
        dist: Dict[str, int] = {}
        for r in rows:
            key = str(r.get(category_field, "unknown")).lower()
            dist[key] = dist.get(key, 0) + 1
        metrics["plan_distribution"] = dist
    return 200, {
        "engine": "Pyodide WASM In-Browser Runtime",
        "query": f"SELECT count(*) AS total_records FROM {_STATE['plural']}",
        "metrics": metrics,
    }


def _coerce_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    fields = _STATE["fields"]
    return {k: _coerce_value(fields.get(k, "str"), v) for k, v in payload.items()}


def _next_pk() -> Any:
    keys = list(_STATE["db"].keys())
    ints = []
    for k in keys:
        try:
            ints.append(int(k))
        except (TypeError, ValueError):
            pass
    if ints:
        return max(ints) + 1
    if keys:
        return f"ID_{len(keys) + 1}"
    return 1


def handle_request(method: str, path: str, body_json: str = "") -> str:
    """Handles one HTTP request; returns a JSON envelope string."""
    if not _STATE.get("configured"):
        return _envelope(500, "application/problem+json", _problem(
            500, "Internal Server Error", "Runtime not configured", path))

    method = method.upper()
    parts = urlsplit(path)
    route = parts.path
    if route.startswith("/api/v1"):
        route = route[len("/api/v1"):]
    query = parse_qs(parts.query)
    plural = _STATE["plural"]
    pk = _STATE["pk"]

    if method == "GET" and route == "/healthz":
        return _envelope(200, "application/json", {
            "status": "healthy",
            "service": _STATE["service"],
            "records": len(_STATE["db"]),
        })

    if method == "GET" and route == "/records":
        items = _rows()
        limit_raw = (query.get("limit") or [None])[0]
        try:
            limit = int(limit_raw) if limit_raw else len(items)
        except (TypeError, ValueError):
            limit = len(items)
        offset_raw = (query.get("offset") or ["0"])[0]
        try:
            offset = max(0, int(offset_raw))
        except (TypeError, ValueError):
            offset = 0
        return _envelope(200, "application/json", {
            "items": items[offset:offset + limit],
            "total_records": len(items),
            "dataset_source": _STATE["dataset_source"],
            "inferred_fields": len(_STATE["fields"]),
            "status": "success",
        })

    if route == f"/{plural}/analytics/summary" and method == "GET":
        status, body = _analytics(route)
        return _envelope(status, "application/json", body)

    item_match = re.fullmatch(rf"/{re.escape(plural)}/([^/]+)", route)

    if route == f"/{plural}":
        if method == "GET":
            status, body = _list_response(query, route)
            ctype = "application/problem+json" if status >= 400 else "application/json"
            return _envelope(status, ctype, body)
        if method == "POST":
            try:
                payload = json.loads(body_json) if body_json else {}
            except json.JSONDecodeError:
                return _envelope(422, "application/problem+json", _problem(
                    422, "Unprocessable Entity",
                    "Malformed JSON body syntax in request payload", route, "malformed-json"))
            if not isinstance(payload, dict):
                return _envelope(422, "application/problem+json", _problem(
                    422, "Unprocessable Entity",
                    "Request body must be a JSON object", route, "unprocessable-entity"))
            record = _coerce_payload(payload)
            if pk not in record or record.get(pk) in (None, ""):
                record[pk] = _next_pk()
            _STATE["db"][str(record[pk])] = record
            return _envelope(201, "application/json", record)
        return _envelope(405, "application/problem+json", _problem(
            405, "Method Not Allowed", f"Method '{method}' is not supported on this route", route))

    if item_match:
        ident = item_match.group(1)
        key = str(ident)
        row = _STATE["db"].get(key)
        if row is None:
            # tolerate numeric-string pk lookups
            for k, r in _STATE["db"].items():
                if str(r.get(pk)) == key:
                    row, key = r, k
                    break
        if method == "GET":
            if row is None:
                return _envelope(404, "application/problem+json", _problem(
                    404, "Not Found",
                    f"Record with identifier '{ident}' was not found", route, "not-found"))
            return _envelope(200, "application/json", row)
        if method == "PATCH":
            if row is None:
                return _envelope(404, "application/problem+json", _problem(
                    404, "Not Found",
                    f"Record with identifier '{ident}' was not found", route, "not-found"))
            try:
                patch = json.loads(body_json) if body_json else {}
            except json.JSONDecodeError:
                return _envelope(422, "application/problem+json", _problem(
                    422, "Unprocessable Entity",
                    "Malformed JSON body syntax in request payload", route, "malformed-json"))
            if isinstance(patch, dict):
                row.update(_coerce_payload({k: v for k, v in patch.items() if k != pk}))
            return _envelope(200, "application/json", row)
        if method == "DELETE":
            if row is None:
                return _envelope(404, "application/problem+json", _problem(
                    404, "Not Found",
                    f"Record with identifier '{ident}' was not found", route, "not-found"))
            del _STATE["db"][key]
            return _envelope(204, "application/json", {"status": "deleted"})
        return _envelope(405, "application/problem+json", _problem(
            405, "Method Not Allowed", f"Method '{method}' is not supported on this route", route))

    return _envelope(404, "application/problem+json", _problem(
        404, "Not Found", f"Endpoint route '{route}' was not found on this service", route, "route-not-found"))
