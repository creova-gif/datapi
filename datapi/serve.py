"""
Local-host control-plane scaffold for the Approach B hosted platform.

`datapi serve` exposes the same infer -> plan -> generate pipeline over HTTP
that the multi-tenant cloud platform will front (see
docs/designs/2026-11-30-approach-b-hosted-platform.md). It is intentionally
stdlib-only and binds to localhost by default: jobs are keyed by id, generation
runs synchronously per request, and artifacts land under --jobs-dir.

Security model (scaffold): accepts server-local file paths only — no upload
endpoint yet — and binds to 127.0.0.1 by default. Without ``--tenants`` it
applies no auth (loopback-only, JSON-only POSTs); with ``--tenants`` it
requires ``Authorization: Bearer <key>`` per tenant and isolates jobs and
artifacts per tenant. The production path in the design doc replaces this
with authenticated multipart upload + isolated per-tenant build workers.
"""

import hashlib
import hmac
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from urllib.parse import urlparse

from datapi.infer import infer_from_file, infer_from_directory
from datapi.planner import create_api_plan
from datapi.generator import generate_project

_MOCK_MAX = 1000
_LOOPBACK_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_DEFAULT_TENANT_DIR = "_default"


class TenantAuth:
    """API-key -> tenant authentication for the hosted control plane.

    Config file shape::

        {"tenants": {"acme": {"name": "Acme", "keys": ["dapi_...", "sha256:<hex>"]}}}

    Keys may be plaintext (hashed with SHA-256 at load and never stored)
    or pre-hashed as ``sha256:<hex>``. Comparison is constant-time.
    """

    def __init__(self, tenants: Dict[str, Dict[str, Any]]):
        # digest -> tenant_id
        self._keys: Dict[str, str] = {}
        self.tenants: Dict[str, Dict[str, Any]] = tenants
        for tenant_id, cfg in tenants.items():
            for key in cfg.get("keys") or []:
                digest = self._digest(key)
                if digest:
                    self._keys[digest] = tenant_id

    @staticmethod
    def _digest(key: str) -> Optional[str]:
        key = str(key).strip()
        if not key:
            return None
        if key.startswith("sha256:"):
            return key.split(":", 1)[1].strip() or None
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    @classmethod
    def load(cls, path: Path) -> "TenantAuth":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        tenants = raw.get("tenants")
        if not isinstance(tenants, dict) or not tenants:
            raise ValueError("tenants config must contain a non-empty 'tenants' object")
        return cls(tenants)

    def authenticate(self, authorization: Optional[str]) -> Optional[str]:
        """Returns the tenant_id for a valid 'Bearer <key>' header."""
        if not authorization or not authorization.lower().startswith("bearer "):
            return None
        token = authorization.split(None, 1)[1].strip()
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for known, tenant_id in self._keys.items():
            if hmac.compare_digest(digest, known):
                return tenant_id
        return None

    def __len__(self) -> int:
        return len(self._keys)


class JobRegistry:
    """In-process job store. The cloud design swaps this for a durable DB."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def create(self, spec: Dict[str, Any], tenant_id: Optional[str] = None) -> Dict[str, Any]:
        job = {
            "job_id": uuid.uuid4().hex[:12],
            "status": "queued",
            "spec": spec,
            "tenant_id": tenant_id,
            "output_dir": None,
            "files": [],
            "error": None,
        }
        with self._lock:
            self._jobs[job["job_id"]] = job
        return job

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, tenant_id: Optional[str] = None) -> list:
        with self._lock:
            jobs = list(self._jobs.values())
        if tenant_id is not None:
            jobs = [j for j in jobs if j.get("tenant_id") == tenant_id]
        return jobs

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)


def run_generation(job: Dict[str, Any], jobs_dir: Path, registry: JobRegistry) -> None:
    """Executes the datapi pipeline for one job; same steps as `datapi generate`."""
    job_id = job["job_id"]
    spec = job["spec"]
    registry.update(job_id, status="running")
    try:
        data_path = Path(spec["data"])
        if data_path.is_dir():
            schemas = infer_from_directory(data_path)
        else:
            schemas = infer_from_file(data_path, resource_name=spec.get("name"))
        plan = create_api_plan(
            schemas,
            intent=spec.get("intent"),
            auth_enabled=bool(spec.get("auth")),
            mock_count=int(spec.get("mock") or 0),
        )
        tenant_dir = _DEFAULT_TENANT_DIR if not job.get("tenant_id") else job["tenant_id"]
        out_dir = (jobs_dir / tenant_dir / job_id).resolve()
        files = generate_project(plan, out_dir)
        registry.update(
            job_id,
            status="succeeded",
            output_dir=str(out_dir),
            files=sorted(files.keys()),
        )
    except Exception as exc:  # job boundary: record failure, keep server alive
        registry.update(job_id, status="failed", error=str(exc))


def make_handler(jobs_dir: Path, registry: JobRegistry, auth: Optional[TenantAuth] = None):
    class ServeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _caller_tenant(self) -> Optional[str]:
            """Tenant for this request; raises _Unauthorized via sentinel None+flag."""
            if auth is None:
                return None
            return auth.authenticate(self.headers.get("Authorization"))

        def _unauthorized(self) -> bool:
            return auth is not None and self._caller_tenant() is None

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Optional[Dict[str, Any]]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1_000_000:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            return payload if isinstance(payload, dict) else None

        def do_GET(self):
            if self.path == "/healthz":
                self._send_json(200, {"status": "healthy", "service": "datapi-serve"})
                return
            if auth is not None and self._unauthorized():
                self._send_json(401, {"detail": "invalid or missing API key"})
                return
            tenant = self._caller_tenant()
            if self.path == "/v1/jobs":
                self._send_json(200, {"jobs": registry.list(tenant)})
            elif self.path.startswith("/v1/jobs/"):
                job = registry.get(self.path.rsplit("/", 1)[-1])
                if job is None or (auth is not None and job.get("tenant_id") != tenant):
                    self._send_json(404, {"detail": "job not found"})
                else:
                    self._send_json(200, job)
            else:
                self._send_json(404, {"detail": "not found"})

        def do_POST(self):
            if self.path != "/v1/generate":
                self._send_json(404, {"detail": "not found"})
                return
            # The scaffold has no auth, so job submission must not be reachable
            # from a browser: requiring a JSON Content-Type makes every request
            # a CORS preflight, and a non-loopback Origin is rejected outright.
            origin = self.headers.get("Origin")
            if origin:
                origin_host = urlparse(origin).hostname
                if origin_host not in _LOOPBACK_HOSTNAMES:
                    self._send_json(403, {"detail": "cross-origin submissions are not allowed"})
                    return
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._send_json(415, {"detail": "Content-Type must be application/json"})
                return
            tenant = self._caller_tenant()
            if auth is not None and tenant is None:
                self._send_json(401, {"detail": "invalid or missing API key"})
                return
            spec = self._read_json_body()
            if spec is None:
                self._send_json(400, {"detail": "request body must be a JSON object"})
                return
            data = spec.get("data")
            if not isinstance(data, str) or not data:
                self._send_json(422, {"detail": "'data' (server-local file/directory path) is required"})
                return
            if not Path(data).exists():
                self._send_json(422, {"detail": f"data path does not exist: {data}"})
                return
            try:
                mock = int(spec.get("mock") or 0)
            except (TypeError, ValueError):
                mock = -1
            if mock < 0 or mock > _MOCK_MAX:
                self._send_json(422, {"detail": f"'mock' must be an integer between 0 and {_MOCK_MAX}"})
                return

            job = registry.create(spec, tenant_id=tenant)
            thread = threading.Thread(
                target=run_generation, args=(job, jobs_dir, registry), daemon=True
            )
            thread.start()
            self._send_json(202, {"job_id": job["job_id"], "status": "queued"})

    return ServeHandler


def serve(host: str, port: int, jobs_dir: Path, auth: Optional[TenantAuth] = None) -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    registry = JobRegistry()
    httpd = ThreadingHTTPServer((host, port), make_handler(jobs_dir, registry, auth))
    if auth is not None:
        print(f"   Tenants:  {len(auth.tenants)} configured ({len(auth)} API keys)")
    if host not in _LOOPBACK_HOSTNAMES:
        print(
            f"WARNING: binding to {host!r} exposes unauthenticated job "
            "submission on the network. The scaffold has no auth — "
            "keep it on 127.0.0.1 unless you know what you are doing."
        )
    print("\n🌐 datapi serve — local hosted-platform scaffold")
    print(f"   URL:      http://{host}:{port}")
    print(f"   Jobs dir: {jobs_dir}")
    print("   POST /v1/generate  {'data': '/abs/path/data.csv', 'auth': true}")
    print("   GET  /v1/jobs/{id}  |  /v1/jobs  |  /healthz")
    print("   Press Ctrl+C to stop.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
