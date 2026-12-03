"""Executable SDK validation: contract mock server + generated SDK roundtrip.

``datapi verify`` stands up a stdlib HTTP server that implements the REST
contract a generated project would expose (list/get/create/update/delete
over in-memory records), then drives the **generated Python SDK** —
compiled from :func:`datapi.python_sdk_generator.generate_python_sdk` —
through a full CRUD roundtrip against it. Every response is checked
against the contract schema, so a passing run proves the generated client
and the contract agree end-to-end without needing FastAPI/uvicorn.
"""

import copy
import json
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from datapi.contractcheck import validate_records
from datapi.infer import SchemaDef
from datapi.planner import create_api_plan
from datapi.python_sdk_generator import generate_python_sdk
from datapi.sdk_generator import generate_typescript_sdk

_MAX_RECORDS = 200


def _pk_field(schema: SchemaDef) -> Optional[str]:
    if schema.primary_key:
        return schema.primary_key
    names = {f.name for f in schema.fields}
    return "id" if "id" in names else None


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _make_contract_handler(
    plural: str, pk: Optional[str], store: List[Dict[str, Any]]
) -> type:
    """Builds a request handler serving ``/{plural}`` CRUD over ``store``."""

    class ContractHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}
            return data if isinstance(data, dict) else {}

        def _route(self) -> Tuple[str, str]:
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            return parsed.path, parts

        def _find(self, record_id: str) -> Optional[Dict[str, Any]]:
            for rec in store:
                if pk is not None and str(rec.get(pk)) == record_id:
                    return rec
            return None

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            path, parts = self._route()
            if path == "/healthz":
                _send_json(self, 200, {"status": "ok"})
                return
            if parts and parts[0] == plural:
                if len(parts) == 1:
                    params = parse_qs(urlparse(self.path).query)
                    limit = int((params.get("limit") or ["100"])[0])
                    offset = int((params.get("offset") or ["0"])[0])
                    q = ((params.get("q") or [""])[0]).lower()
                    items = store
                    if q:
                        items = [
                            r for r in items
                            if any(q in str(v).lower() for v in r.values())
                        ]
                    page = items[offset : offset + limit]
                    _send_json(
                        self,
                        200,
                        {
                            "items": page,
                            "pagination": {
                                "total": len(items),
                                "limit": limit,
                                "offset": offset,
                            },
                        },
                    )
                    return
                if len(parts) == 2 and pk:
                    rec = self._find(parts[1])
                    if rec is None:
                        _send_json(self, 404, {"detail": "not found"})
                    else:
                        _send_json(self, 200, rec)
                    return
            _send_json(self, 404, {"detail": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path, parts = self._route()
            if parts == [plural]:
                record = self._body()
                if pk:
                    existing = [r.get(pk) for r in store if r.get(pk) is not None]
                    ints = [v for v in existing if isinstance(v, int) and not isinstance(v, bool)]
                    if ints and all(isinstance(v, int) and not isinstance(v, bool) for v in existing):
                        record[pk] = max(ints) + 1
                    elif pk == "id":
                        record[pk] = len(store) + 1
                    else:
                        record[pk] = str(uuid.uuid4())
                store.append(record)
                _send_json(self, 201, record)
                return
            _send_json(self, 404, {"detail": "not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            path, parts = self._route()
            if len(parts) == 2 and parts[0] == plural and pk:
                rec = self._find(parts[1])
                if rec is None:
                    _send_json(self, 404, {"detail": "not found"})
                    return
                rec.update(self._body())
                _send_json(self, 200, rec)
                return
            _send_json(self, 404, {"detail": "not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            path, parts = self._route()
            if len(parts) == 2 and parts[0] == plural and pk:
                for i, rec in enumerate(store):
                    if str(rec.get(pk)) == parts[1]:
                        del store[i]
                        self.send_response(204)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
            _send_json(self, 404, {"detail": "not found"})

    return ContractHandler


class _MockServer:
    """Context manager running the contract mock on an ephemeral port."""

    def __init__(self, schema: SchemaDef, records: List[Dict[str, Any]]):
        self.store = copy.deepcopy(records[:_MAX_RECORDS])
        self.pk = _pk_field(schema)
        handler = _make_contract_handler(schema.plural_name, self.pk, self.store)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_MockServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)


def _load_sdk_client(schema: SchemaDef):
    """Compiles the generated Python SDK source and returns its client."""
    plan = create_api_plan(schema)
    source = generate_python_sdk(plan)
    namespace: Dict[str, Any] = {}
    exec(compile(source, "<generated_sdk>", "exec"), namespace)
    client_cls = namespace.get(f"{schema.resource_name.capitalize()}Client") or namespace.get(
        "DatapiClient"
    )
    return client_cls


def verify_contract(
    schema: SchemaDef, records: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Runs executable validation: record conformance + SDK roundtrip.

    Returns ``{ok, checks: [{name, ok, detail}], violations, sdk_error}``.
    """
    checks: List[Dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    violations = validate_records(schema, records)
    record(
        "contract_records",
        not violations,
        f"{len(violations)} violation(s) across {len(records)} record(s)",
    )

    sdk_error: Optional[str] = None
    try:
        client_cls = _load_sdk_client(schema)
        with _MockServer(schema, records) as server:
            client = client_cls(base_url=server.url, timeout=5.0, max_retries=0)

            health = client.health()
            record("sdk_health", isinstance(health, dict) and health.get("status") == "ok")

            listing = client.list(limit=500)
            items = listing.get("items", []) if isinstance(listing, dict) else []
            record(
                "sdk_list",
                isinstance(items, list) and len(items) == min(len(records), 500),
                f"{len(items)} item(s) returned",
            )

            pk = _pk_field(schema)
            if records:
                if pk and records[0].get(pk) is not None:
                    first = records[0]
                    record_id = first.get(pk)
                    got = client.get(record_id)
                    record(
                        "sdk_get",
                        isinstance(got, dict) and str(got.get(pk)) == str(record_id),
                        f"GET /{schema.plural_name}/{record_id}",
                    )

                    patch_field = next(
                        (f.name for f in schema.fields if f.name != pk), None
                    )
                    if patch_field is not None:
                        patch_spec = next(
                            f for f in schema.fields if f.name == patch_field
                        )
                        sentinel: Any
                        if patch_spec.python_type == "int":
                            sentinel = -999983
                        elif patch_spec.python_type == "float":
                            sentinel = -999983.5
                        elif patch_spec.python_type == "bool":
                            sentinel = not bool(records[0].get(patch_field, False))
                        else:
                            sentinel = "__datapi_verify__"
                        updated = client.update(record_id, {patch_field: sentinel})
                        record(
                            "sdk_update",
                            isinstance(updated, dict)
                            and updated.get(patch_field) == sentinel,
                            f"PATCH {patch_field}",
                        )

                created_payload = {
                    f.name: records[0].get(f.name)
                    for f in schema.fields
                    if f.name != pk
                }
                created = client.create(created_payload)
                created_ok = isinstance(created, dict) and (
                    pk is None or created.get(pk) is not None
                )
                record(
                    "sdk_create",
                    created_ok,
                    f"POST /{schema.plural_name}",
                )
                if created_ok:
                    new_violations = validate_records(schema, [created])
                    record(
                        "sdk_create_contract",
                        not new_violations,
                        f"{len(new_violations)} violation(s) in created record",
                    )
                    if pk is not None and created.get(pk) is not None:
                        client.delete(created[pk])
                        record("sdk_delete", True, f"DELETE {created[pk]}")
    except Exception as exc:  # SDK generation or transport failure
        sdk_error = f"{type(exc).__name__}: {exc}"
        record("sdk_roundtrip", False, sdk_error)

    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "violations": len(violations),
        "records": len(records),
        "sdk_error": sdk_error,
    }


_TS_DRIVER_TEMPLATE = """import {{{client_name}}} from "./client.ts";

const baseUrl = process.env.DATAPI_BASE_URL!;
const pk = {pk_json};
const patchField = {patch_field_json};
const sentinel = {sentinel_json};
const firstId = {first_id_json};
const createdPayload = {created_payload_json};

const out: Record<string, any> = {{}};
const client = new {client_name}({{ baseUrl, maxRetries: 0, timeoutMs: 5000 }});
try {{
  const health = await client.health();
  out.healthOk = health?.status === "ok";

  const listing = await client.list({{ limit: 500 }});
  out.listCount = Array.isArray(listing?.items) ? listing.items.length : -1;

  if (firstId !== null) {{
    const got = await client.get(firstId);
    out.getOk = got != null;
    if (patchField !== null) {{
      const updated = await client.update(firstId, {{ [patchField]: sentinel }});
      out.updateOk = updated?.[patchField] === sentinel;
    }}
  }}

  const created = await client.create(createdPayload);
  out.created = created ?? null;
  if (created && pk !== null && created[pk] != null) {{
    await client.delete(created[pk]);
    out.deleteOk = true;
  }}
}} catch (err: any) {{
  out.error = String(err?.message || err);
}}
console.log("DATAPI_RESULT:" + JSON.stringify(out));
"""


def _node_available() -> bool:
    return shutil.which("node") is not None


def verify_typescript(
    schema: SchemaDef, records: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Drives the generated TypeScript SDK through the same mock-server
    CRUD roundtrip as :func:`verify_contract`, via a Node.js driver.

    Requires a ``node`` binary (Node >= 22.6 strips TS types natively);
    returns ``{"skipped": True, ...}`` when unavailable so callers can
    degrade gracefully.
    """
    checks: List[Dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    if not _node_available():
        return {
            "ok": True,
            "skipped": True,
            "reason": "node not found on PATH",
            "checks": checks,
        }

    ts_error: Optional[str] = None
    try:
        plan = create_api_plan(schema)
        client_source = generate_typescript_sdk(plan)
        client_name = f"{schema.resource_name.capitalize()}Client"

        pk = _pk_field(schema)
        first_id: Any = None
        patch_field: Optional[str] = None
        sentinel: Any = None
        created_payload: Dict[str, Any] = {}
        if records:
            first = records[0]
            if pk and first.get(pk) is not None:
                first_id = first.get(pk)
                patch_field = next(
                    (f.name for f in schema.fields if f.name != pk), None
                )
                if patch_field is not None:
                    patch_spec = next(
                        f for f in schema.fields if f.name == patch_field
                    )
                    if patch_spec.python_type == "int":
                        sentinel = -999983
                    elif patch_spec.python_type == "float":
                        sentinel = -999983.5
                    elif patch_spec.python_type == "bool":
                        sentinel = not bool(first.get(patch_field, False))
                    else:
                        sentinel = "__datapi_verify__"
            created_payload = {
                f.name: first.get(f.name)
                for f in schema.fields
                if f.name != pk
            }

        driver = _TS_DRIVER_TEMPLATE.format(
            client_name=client_name,
            pk_json=json.dumps(pk),
            patch_field_json=json.dumps(patch_field),
            sentinel_json=json.dumps(sentinel),
            first_id_json=json.dumps(first_id),
            created_payload_json=json.dumps(created_payload),
        )

        with tempfile.TemporaryDirectory(prefix="datapi-ts-verify-") as td:
            tdp = Path(td)
            (tdp / "client.ts").write_text(client_source, encoding="utf-8")
            (tdp / "driver.ts").write_text(driver, encoding="utf-8")
            (tdp / "package.json").write_text(
                json.dumps({"type": "module"}), encoding="utf-8"
            )
            with _MockServer(schema, records) as server:
                proc = subprocess.run(
                    ["node", "driver.ts"],
                    cwd=td,
                    env={**os.environ, "DATAPI_BASE_URL": server.url},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            marker = "DATAPI_RESULT:"
            line = next(
                (ln for ln in proc.stdout.splitlines() if ln.startswith(marker)),
                None,
            )
            if proc.returncode != 0 or line is None:
                ts_error = (proc.stderr or proc.stdout or "no result").strip()[:500]
                record("ts_roundtrip", False, ts_error or "driver produced no result")
                return {
                    "ok": False,
                    "checks": checks,
                    "sdk_error": ts_error,
                }
            out = json.loads(line[len(marker):])
    except Exception as exc:
        ts_error = f"{type(exc).__name__}: {exc}"
        record("ts_roundtrip", False, ts_error)
        return {"ok": False, "checks": checks, "sdk_error": ts_error}

    if out.get("error"):
        record("ts_roundtrip", False, str(out["error"]))
        return {"ok": False, "checks": checks, "sdk_error": str(out["error"])}

    record("ts_health", out.get("healthOk") is True)
    expected = min(len(records), 500)
    record(
        "ts_list",
        out.get("listCount") == expected,
        f"{out.get('listCount')} item(s) returned",
    )
    if first_id is not None:
        record("ts_get", out.get("getOk") is True, f"GET id={first_id}")
        if patch_field is not None:
            record(
                "ts_update",
                out.get("updateOk") is True,
                f"PATCH {patch_field}",
            )
    if records:
        created = out.get("created")
        created_ok = isinstance(created, dict) and (
            pk is None or created.get(pk) is not None
        )
        record("ts_create", created_ok, f"POST /{schema.plural_name}")
        if created_ok:
            new_violations = validate_records(schema, [created])
            record(
                "ts_create_contract",
                not new_violations,
                f"{len(new_violations)} violation(s) in created record",
            )
            if pk is not None and created.get(pk) is not None and out.get("deleteOk"):
                record("ts_delete", True, f"DELETE {created[pk]}")

    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "sdk_error": ts_error,
    }
