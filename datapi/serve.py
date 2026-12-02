"""
Local-host control-plane scaffold for the Approach B hosted platform.

`datapi serve` exposes the same infer -> plan -> generate pipeline over HTTP
that the multi-tenant cloud platform will front (see
docs/designs/2026-11-30-approach-b-hosted-platform.md). It is intentionally
stdlib-only and binds to localhost by default: jobs are keyed by id, generation
runs synchronously per request, and artifacts land under --jobs-dir.

Security model (scaffold): binds to localhost by default and accepts either
JSON specs pointing at server-local paths or authenticated multipart uploads
(``--max-upload-mb`` capped, filenames sanitized, stored per-tenant under
``<jobs-dir>/<tenant>/_uploads/``). Without ``--tenants`` it applies no auth
(loopback-only, non-loopback Origins rejected); with ``--tenants`` it requires
``Authorization: Bearer <key>`` per tenant and isolates jobs, uploads, and
artifacts per tenant. The production path in the design doc replaces local
disk staging with object storage and isolated per-tenant build workers.
"""

import hashlib
import hmac
import io
import json
import re
import sqlite3
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from urllib.parse import urlparse

from datapi.infer import infer_from_file, infer_from_directory
from datapi.planner import create_api_plan
from datapi.generator import generate_project
from datapi.jobqueue import JobScheduler, ProcessJobRunner
from datapi.metering import UsageMeter
from datapi.multipart import MultipartError, parse_multipart

_MOCK_MAX = 1000
_LOOPBACK_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_DEFAULT_TENANT_DIR = "_default"
_DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _sanitize_upload_name(filename: str) -> str:
    """Reduce an uploaded filename to a safe single path component."""
    base = re.split(r"[\\/]", filename)[-1].strip().strip(".")
    if not base:
        raise ValueError("upload filename is empty")
    return base[:128]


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
            limits = cfg.get("limits") or {}
            for name in ("jobs_per_day", "concurrent"):
                if name in limits:
                    value = limits[name]
                    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                        raise ValueError(
                            f"tenant '{tenant_id}' limit '{name}' must be a positive integer"
                        )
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

    def limits(self, tenant_id: Optional[str]) -> Dict[str, Any]:
        """Plan limits for a tenant: {"jobs_per_day": int, "concurrent": int}."""
        if tenant_id is None:
            return {}
        return dict(self.tenants.get(tenant_id, {}).get("limits") or {})

    def __len__(self) -> int:
        return len(self._keys)


class JobRegistry:
    """Job store backed by an in-memory dict plus optional SQLite durability.

    With ``db_path`` set, every create/update is upserted into a ``jobs``
    table and existing rows are loaded at boot, so job history survives
    control-plane restarts. Without it the registry is memory-only.
    """

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        tenant_id TEXT,
        status TEXT NOT NULL,
        spec TEXT NOT NULL,
        output_dir TEXT,
        files TEXT NOT NULL DEFAULT '[]',
        error TEXT
    )
    """

    def __init__(self, db_path: Optional[Path] = None):
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._cancelled: set = set()
        self._db_path = Path(db_path) if db_path else None
        if self._db_path is not None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(self._SCHEMA)
            self._load()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _load(self) -> None:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs").fetchall()
        for row in rows:
            self._jobs[row["job_id"]] = {
                "job_id": row["job_id"],
                "tenant_id": row["tenant_id"],
                "status": row["status"],
                "spec": json.loads(row["spec"]),
                "output_dir": row["output_dir"],
                "files": json.loads(row["files"]),
                "error": row["error"],
            }

    def _persist(self, job: Dict[str, Any]) -> None:
        if self._db_path is None:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO jobs"
                " (job_id, tenant_id, status, spec, output_dir, files, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job["job_id"],
                    job.get("tenant_id"),
                    job["status"],
                    json.dumps(job.get("spec") or {}),
                    job.get("output_dir"),
                    json.dumps(job.get("files") or []),
                    job.get("error"),
                ),
            )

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
            self._persist(job)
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
                self._persist(self._jobs[job_id])

    def request_cancel(self, job_id: str) -> None:
        """Marks a live job cancelled; runners check ``is_cancelled``."""
        with self._lock:
            self._cancelled.add(job_id)
            if job_id in self._jobs:
                self._jobs[job_id]["status"] = "cancelled"
                self._persist(self._jobs[job_id])

    def is_cancelled(self, job_id: str) -> bool:
        return job_id in self._cancelled


class JobTimeoutError(Exception):
    """Raised when a job's cooperative deadline passes mid-pipeline."""


class JobCancelledError(Exception):
    """Raised when a job is cancelled between pipeline stages."""


def build_project(
    spec: Dict[str, Any],
    jobs_dir: Path,
    tenant_id: Optional[str],
    job_id: str,
    deadline: Optional[float] = None,
    should_abort: Optional[Callable[[], bool]] = None,
):
    """Runs infer -> plan -> generate for one job.

    Returns ``(out_dir, files)``. ``deadline`` is a ``time.monotonic()``
    checkpoint and ``should_abort`` a callable checked between pipeline
    stages; exceeding the deadline raises ``JobTimeoutError``, a true
    ``should_abort`` raises ``JobCancelledError``. Used by both the
    in-process thread runner and the isolated subprocess worker
    (``datapi.jobworker``).
    """

    def _check() -> None:
        if deadline is not None and time.monotonic() > deadline:
            raise JobTimeoutError("job timeout exceeded")
        if should_abort is not None and should_abort():
            raise JobCancelledError("job cancelled")

    data_path = Path(spec["data"])
    if data_path.is_dir():
        schemas = infer_from_directory(data_path)
    else:
        schemas = infer_from_file(data_path, resource_name=spec.get("name"))
    _check()
    plan = create_api_plan(
        schemas,
        intent=spec.get("intent"),
        auth_enabled=bool(spec.get("auth")),
        mock_count=int(spec.get("mock") or 0),
    )
    _check()
    tenant_dir = _DEFAULT_TENANT_DIR if not tenant_id else tenant_id
    out_dir = (jobs_dir / tenant_dir / job_id).resolve()
    files = generate_project(plan, out_dir)
    return out_dir, files


def run_generation(
    job: Dict[str, Any],
    jobs_dir: Path,
    registry: JobRegistry,
    timeout_seconds: Optional[float] = None,
) -> None:
    """Executes the datapi pipeline for one job; same steps as `datapi generate`.

    ``timeout_seconds`` is a cooperative deadline checked between pipeline
    stages — stdlib Python cannot interrupt a running thread, so exceeding
    it marks the job ``timeout`` at the next checkpoint rather than killing
    in-flight work. ``ProcessJobRunner`` jobs get a hard kill instead.
    """
    job_id = job["job_id"]
    spec = job["spec"]
    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None

    if registry.is_cancelled(job_id):
        return
    registry.update(job_id, status="running")
    try:
        out_dir, files = build_project(
            spec,
            jobs_dir,
            job.get("tenant_id"),
            job_id,
            deadline=deadline,
            should_abort=lambda: registry.is_cancelled(job_id),
        )
        if registry.is_cancelled(job_id):
            return
        registry.update(
            job_id,
            status="succeeded",
            output_dir=str(out_dir),
            files=sorted(files.keys()),
        )
    except JobCancelledError:
        registry.update(job_id, status="cancelled")
    except JobTimeoutError:
        if not registry.is_cancelled(job_id):
            registry.update(job_id, status="timeout", error=f"exceeded {timeout_seconds}s job timeout")
    except Exception as exc:  # job boundary: record failure, keep server alive
        if not registry.is_cancelled(job_id):
            registry.update(job_id, status="failed", error=str(exc))


def make_handler(
    jobs_dir: Path,
    registry: JobRegistry,
    auth: Optional[TenantAuth] = None,
    scheduler=None,
    meter: Optional[UsageMeter] = None,
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD_BYTES,
):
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

        def _cancel_job(self) -> None:
            job_id = self.path[len("/v1/jobs/"):-len("/cancel")]
            if not job_id or "/" in job_id:
                self._send_json(404, {"detail": "not found"})
                return
            tenant = self._caller_tenant()
            if auth is not None and tenant is None:
                self._send_json(401, {"detail": "invalid or missing API key"})
                return
            job = registry.get(job_id)
            if job is None or (auth is not None and job.get("tenant_id") != tenant):
                self._send_json(404, {"detail": "job not found"})
                return
            if job.get("status") not in ("queued", "running"):
                self._send_json(409, {"detail": f"job cannot be cancelled from status '{job.get('status')}'"})
                return
            registry.request_cancel(job_id)
            worker_killed = scheduler.cancel(job_id) if scheduler is not None else False
            self._send_json(
                200, {"job_id": job_id, "status": "cancelled", "worker_killed": worker_killed}
            )

        def _send_job_download(self, job_id: str, tenant: Optional[str]) -> None:
            """Streams the generated project for a succeeded job as a zip."""
            job = registry.get(job_id)
            if job is None or (auth is not None and job.get("tenant_id") != tenant):
                self._send_json(404, {"detail": "job not found"})
                return
            if job.get("status") != "succeeded" or not job.get("output_dir"):
                self._send_json(409, {"detail": "job has no artifacts yet"})
                return
            out_dir = Path(job["output_dir"])
            if not out_dir.is_dir():
                self._send_json(410, {"detail": "artifacts are no longer on disk"})
                return
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for path in sorted(out_dir.rglob("*")):
                    if path.is_file():
                        zf.write(path, path.relative_to(out_dir).as_posix())
            body = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header(
                "Content-Disposition", f'attachment; filename="datapi-{job_id}.zip"'
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_multipart_spec(self, tenant: Optional[str]) -> Optional[Dict[str, Any]]:
            """Parse a multipart/form-data body into a generation spec.

            File parts named ``data`` are stored under
            ``<jobs-dir>/<tenant>/_uploads/<id>/`` and become ``spec["data"]``
            (a single file path, or the upload dir for multi-file datasets).
            Text parts become spec fields; ``auth`` coerces to bool. Returns
            None after sending an error response on any failure.
            """
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send_json(400, {"detail": "multipart body requires a Content-Length"})
                return None
            if length > max_upload_bytes:
                self._send_json(413, {"detail": f"request body exceeds {max_upload_bytes} bytes"})
                return None
            body = self.rfile.read(length)
            try:
                parts = parse_multipart(
                    self.headers.get("Content-Type") or "", body, max_upload_bytes
                )
            except MultipartError as exc:
                self._send_json(400, {"detail": str(exc)})
                return None

            spec: Dict[str, Any] = {}
            uploads = []
            for part in parts:
                if part["filename"] is not None:
                    if part["name"] != "data":
                        self._send_json(422, {"detail": f"unsupported file field '{part['name']}'; use 'data'"})
                        return None
                    uploads.append(part)
                    continue
                try:
                    value = part["data"].decode("utf-8")
                except UnicodeDecodeError:
                    self._send_json(422, {"detail": f"field '{part['name']}' must be UTF-8 text"})
                    return None
                if part["name"] == "auth":
                    spec["auth"] = value.strip().lower() in ("1", "true", "yes", "on")
                else:
                    spec[part["name"]] = value

            if uploads:
                tenant_dir = _DEFAULT_TENANT_DIR if not tenant else tenant
                upload_dir = (jobs_dir / tenant_dir / "_uploads" / uuid.uuid4().hex[:12]).resolve()
                try:
                    upload_dir.mkdir(parents=True, exist_ok=False)
                    saved = []
                    used_names = set()
                    for part in uploads:
                        fname = _sanitize_upload_name(part["filename"] or "upload.bin")
                        if fname in used_names:
                            stem, dot, ext = fname.partition(".")
                            fname = f"{stem}-{uuid.uuid4().hex[:4]}{dot}{ext}"[:128]
                        used_names.add(fname)
                        target = upload_dir / fname
                        target.write_bytes(part["data"])
                        saved.append(target)
                except (OSError, ValueError) as exc:
                    self._send_json(422, {"detail": f"could not store upload: {exc}"})
                    return None
                spec["data"] = str(saved[0]) if len(saved) == 1 else str(upload_dir)
            return spec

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
            elif self.path == "/v1/usage":
                if meter is None:
                    self._send_json(404, {"detail": "metering not enabled"})
                else:
                    limits = auth.limits(tenant) if auth is not None else {}
                    self._send_json(200, meter.summary(tenant, limits))
            elif self.path.startswith("/v1/jobs/"):
                rest = self.path[len("/v1/jobs/"):]
                segments = rest.split("/")
                if len(segments) == 2 and segments[1] == "download":
                    self._send_job_download(segments[0], tenant)
                else:
                    job = registry.get(segments[0])
                    if job is None or (auth is not None and job.get("tenant_id") != tenant):
                        self._send_json(404, {"detail": "job not found"})
                    else:
                        self._send_json(200, job)
            else:
                self._send_json(404, {"detail": "not found"})

        def do_POST(self):
            # Same CSRF gate as /v1/generate: bodyless cancel POSTs are also
            # reachable from cross-origin browser forms, so reject foreign
            # Origins before doing anything else.
            origin = self.headers.get("Origin")
            if origin:
                origin_host = urlparse(origin).hostname
                if origin_host not in _LOOPBACK_HOSTNAMES:
                    self._send_json(403, {"detail": "cross-origin submissions are not allowed"})
                    return
            if self.path.startswith("/v1/jobs/") and self.path.endswith("/cancel"):
                self._cancel_job()
                return
            if self.path != "/v1/generate":
                self._send_json(404, {"detail": "not found"})
                return
            # Requiring a JSON or multipart Content-Type keeps every request a
            # CORS preflight for browsers; combined with the Origin check above
            # this stops cross-site form posts to the unauthenticated scaffold.
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            is_json = content_type == "application/json"
            is_multipart = content_type == "multipart/form-data"
            if not (is_json or is_multipart):
                self._send_json(415, {"detail": "Content-Type must be application/json or multipart/form-data"})
                return
            tenant = self._caller_tenant()
            if auth is not None and tenant is None:
                self._send_json(401, {"detail": "invalid or missing API key"})
                return
            if meter is not None:
                daily_limit = (auth.limits(tenant) if auth is not None else {}).get("jobs_per_day")
                if daily_limit is not None and meter.jobs_on(tenant) >= int(daily_limit):
                    self._send_json(
                        429,
                        {"detail": f"daily job quota exceeded ({daily_limit} jobs/day for this tenant)"},
                    )
                    return
            if is_multipart:
                spec = self._read_multipart_spec(tenant)
                if spec is None:
                    return
            else:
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
            if scheduler is not None:
                if not scheduler.submit(job):
                    registry.update(job["job_id"], status="failed", error="queue full")
                    self._send_json(429, {"detail": "job queue is full; retry later"})
                    return
            else:
                thread = threading.Thread(
                    target=run_generation, args=(job, jobs_dir, registry), daemon=True
                )
                thread.start()
            if meter is not None:
                meter.record_job(tenant)
            self._send_json(202, {"job_id": job["job_id"], "status": "queued"})

    return ServeHandler


def serve(
    host: str,
    port: int,
    jobs_dir: Path,
    auth: Optional[TenantAuth] = None,
    max_global: int = 4,
    max_per_tenant: Optional[int] = 2,
    max_queue: int = 100,
    timeout_seconds: Optional[float] = 300,
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD_BYTES,
    job_runner: str = "process",
) -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    registry = JobRegistry(db_path=jobs_dir / "jobs.db")
    meter = UsageMeter(jobs_dir / "metering.db")
    per_tenant_limit = None
    if auth is not None:
        per_tenant_limit = lambda t: auth.limits(t).get("concurrent")
    runner = ProcessJobRunner() if job_runner == "process" else run_generation
    scheduler = JobScheduler(
        runner,
        jobs_dir,
        registry,
        max_global=max_global,
        max_per_tenant=max_per_tenant,
        max_queue=max_queue,
        timeout_seconds=timeout_seconds,
        per_tenant_limit=per_tenant_limit,
    )
    httpd = ThreadingHTTPServer(
        (host, port),
        make_handler(jobs_dir, registry, auth, scheduler, meter, max_upload_bytes),
    )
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
