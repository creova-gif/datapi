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
import secrets
import signal
import shutil
import sqlite3
import ssl
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from urllib.parse import parse_qs, urlparse

from datapi.infer import infer_from_file, infer_from_directory
from datapi.planner import create_api_plan
from datapi.generator import generate_project
from datapi.contractcheck import write_contract_artifacts
from datapi.diff import diff_schemas
from datapi.patcher import generate_pr_markdown, patch_consumer_directory
from datapi.jobqueue import JobScheduler, ProcessJobRunner
from datapi.metering import UsageMeter
from datapi.multipart import MultipartError, parse_multipart
from datapi.handoff import build_remediation_handoff
from datapi.githubapp import GitHubAppClient, GitHubError
from datapi.graph import (
    DependencyGraph,
    extract_baseline_dependencies,
    extract_dependencies,
)
from datapi.intelligence import CompatibilityIntel
from datapi.registry import ContractRegistry
from datapi.subscriptions import SubscriptionStore, schema_from_dict, schema_to_dict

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
        # Set by load(): enables persisting admin mutations back to disk.
        self._config_path: Optional[Path] = None
        self._raw: Optional[Dict[str, Any]] = None
        for tenant_id, cfg in tenants.items():
            self._check_limits(tenant_id, cfg.get("limits") or {})
            for entry in cfg.get("keys") or []:
                key = entry.get("key") if isinstance(entry, dict) else entry
                digest = self._digest(key)
                if digest:
                    self._keys[digest] = tenant_id

    @staticmethod
    def _check_limits(tenant_id: str, limits: Dict[str, Any]) -> None:
        for name in ("jobs_per_day", "concurrent"):
            if name in limits:
                value = limits[name]
                if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                    raise ValueError(
                        f"tenant '{tenant_id}' limit '{name}' must be a positive integer"
                    )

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
        auth = cls(tenants)
        auth._config_path = Path(path)
        auth._raw = raw
        return auth

    @property
    def persistent(self) -> bool:
        """True when admin mutations can be written back to the config file."""
        return self._config_path is not None and self._raw is not None

    def _persist(self) -> None:
        if not self.persistent:
            raise ValueError("tenant auth was not loaded from a config file")
        tmp = self._config_path.with_name(self._config_path.name + ".tmp")
        tmp.write_text(json.dumps(self._raw, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._config_path)

    def upsert_tenant(
        self,
        tenant_id: str,
        *,
        name: Optional[str] = None,
        limits: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create or update a tenant's name/limits; persists the config."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant_id):
            raise ValueError("tenant id must match [A-Za-z0-9_-]{1,64}")
        cfg = self.tenants.setdefault(tenant_id, {})
        if name is not None:
            cfg["name"] = str(name)
        if limits is not None:
            self._check_limits(tenant_id, limits)
            cfg["limits"] = dict(limits)
        self._persist()
        return self.describe(tenant_id)

    def issue_key(self, tenant_id: str, *, label: Optional[str] = None) -> Dict[str, str]:
        """Mint a new API key for an existing tenant; returns it once, plaintext."""
        if tenant_id not in self.tenants:
            raise KeyError(f"unknown tenant '{tenant_id}'")
        plaintext = "dapi_" + secrets.token_urlsafe(24)
        digest = "sha256:" + hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
        entry: Dict[str, Any] = {"key": digest}
        if label:
            entry["label"] = str(label)[:128]
        entry["created"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.tenants[tenant_id].setdefault("keys", []).append(entry)
        self._keys[digest.split(":", 1)[1]] = tenant_id
        self._persist()
        return {
            "tenant_id": tenant_id,
            "key": plaintext,
            "key_id": digest.split(":", 1)[1][:12],
        }

    def revoke_key(self, tenant_id: str, key_id: str) -> int:
        """Revoke keys whose sha256 digest starts with ``key_id`` (>=8 hex chars).

        Returns the number of revoked keys; raises KeyError when nothing
        matches or the prefix is ambiguous.
        """
        if tenant_id not in self.tenants:
            raise KeyError(f"unknown tenant '{tenant_id}'")
        key_id = key_id.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8,64}", key_id):
            raise ValueError("key_id must be a hex digest prefix of at least 8 characters")
        cfg = self.tenants[tenant_id]
        entries = cfg.get("keys") or []
        matched = []
        for entry in entries:
            raw = entry.get("key") if isinstance(entry, dict) else entry
            digest = self._digest(raw) or ""
            if digest.startswith(key_id):
                matched.append((entry, digest))
        # Exclude already-revoked duplicates is unnecessary; digest map is 1:1.
        digests = {d for _, d in matched}
        if len(digests) > 1:
            raise ValueError("key_id prefix is ambiguous")
        if not matched:
            raise KeyError("no matching key")
        remove = {id(e) for e, _ in matched}
        cfg["keys"] = [e for e in entries if id(e) not in remove]
        for _, digest in matched:
            self._keys.pop(digest, None)
        self._persist()
        return len(matched)

    def describe(self, tenant_id: str) -> Dict[str, Any]:
        cfg = self.tenants.get(tenant_id, {})
        return {
            "id": tenant_id,
            "name": cfg.get("name"),
            "limits": dict(cfg.get("limits") or {}),
            "keys": len(cfg.get("keys") or []),
        }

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


def _rm_tree(path: Path, stats: Dict[str, int]) -> None:
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    stats["bytes_freed"] += p.stat().st_size
                except OSError:
                    pass
        shutil.rmtree(path)
        stats["dirs_removed"] += 1
    except OSError:
        pass


def gc_artifacts(
    jobs_dir: Path,
    registry: JobRegistry,
    retain_seconds: float,
    now: Optional[float] = None,
) -> Dict[str, int]:
    """Deletes job artifacts older than ``retain_seconds`` (mtime-based).

    Artifact dirs are immutable once written, so directory mtime is a
    reliable completion timestamp — no jobs.db schema change needed.
    Live (``queued``/``running``) jobs are never collected, and ``_uploads``
    staging dirs and ``_results`` files age out on the same cutoff.
    """
    stats = {"dirs_removed": 0, "files_removed": 0, "bytes_freed": 0}
    cutoff = (now if now is not None else time.time()) - retain_seconds
    live_ids = {
        j["job_id"]
        for j in registry.list()
        if j.get("status") in ("queued", "running")
    }
    jobs_root = Path(jobs_dir)
    if not jobs_root.is_dir():
        return stats
    for tenant_dir in jobs_root.iterdir():
        if not tenant_dir.is_dir():
            continue
        if tenant_dir.name == "_results":
            for f in tenant_dir.glob("*.json"):
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    try:
                        f.unlink()
                        stats["files_removed"] += 1
                        stats["bytes_freed"] += st.st_size
                    except OSError:
                        pass
            continue
        for child in tenant_dir.iterdir():
            if not child.is_dir():
                continue
            if child.name == "_uploads":
                for upload in child.iterdir():
                    if (
                        upload.is_dir()
                        and upload.name not in live_ids
                        and upload.stat().st_mtime < cutoff
                    ):
                        _rm_tree(upload, stats)
                continue
            if child.name in live_ids or child.stat().st_mtime >= cutoff:
                continue
            _rm_tree(child, stats)
    return stats


def _open_consumer_pr(
    consumer_dir: str,
    diff,
    patches: Dict[str, str],
    consumer_repo: str,
    github: Dict[str, str],
    spec: Dict[str, Any],
    out_dir: Path,
) -> Dict[str, Any]:
    """Applies consumer patches in a temp copy and opens a GitHub PR.

    ``consumer_dir`` is never mutated — patches are applied to a scratch
    copy so the next drift diff still sees the original sources. Returns
    a result dict recorded in ``drift_report.json``; never raises.
    """
    try:
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "consumer"
            shutil.copytree(consumer_dir, work)
            applied = patch_consumer_directory(work, diff, apply=True)
            contents: Dict[str, str] = {}
            for src in applied:
                rel = Path(src).relative_to(work)
                contents[rel.as_posix()] = (work / rel).read_text(encoding="utf-8")
        if not contents:
            return {"status": "skipped", "reason": "no consumer files changed"}
        pr_body = (out_dir / "pr_body.md").read_text(encoding="utf-8")
        client = GitHubAppClient(
            app_id=github["app_id"],
            private_key_path=github["key_path"],
            api_base=github.get("api_base", "https://api.github.com"),
        )
        title = f"datapi drift: schema changes in {spec.get('repo') or consumer_repo}"
        pr = client.create_pull_request(
            consumer_repo,
            contents,
            title=title,
            body=pr_body,
            base=spec.get("pr_base") or None,
        )
        return {
            "status": "opened",
            "url": pr.get("html_url"),
            "number": pr.get("number"),
            "repo": consumer_repo,
            "files": sorted(contents),
        }
    except (GitHubError, OSError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:  # PR creation is best-effort; drift still succeeds
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


def run_drift(
    spec: Dict[str, Any],
    jobs_dir: Path,
    tenant_id: Optional[str],
    job_id: str,
    deadline: Optional[float] = None,
    should_abort: Optional[Callable[[], bool]] = None,
):
    """Runs drift detection for one webhook-triggered job.

    ``spec`` carries ``baseline`` (SchemaDef JSON path), ``data`` (updated
    source path), optional ``consumer_dir``, ``repo``, ``head_sha``, and
    ``update_baseline``. Writes ``drift_report.json``, ``pr_body.md``, and
    per-file consumer patches under the job artifact dir; returns
    ``(out_dir, files)`` like :func:`build_project`.
    """

    def _check() -> None:
        if deadline is not None and time.monotonic() > deadline:
            raise JobTimeoutError("job timeout exceeded")
        if should_abort is not None and should_abort():
            raise JobCancelledError("job cancelled")

    baseline_path = Path(spec["baseline"])
    baseline = schema_from_dict(json.loads(baseline_path.read_text(encoding="utf-8")))
    _check()
    data_path = Path(spec["data"])
    if data_path.is_dir():
        raise ValueError("drift jobs require a single-source data path, not a directory")
    new_schema = infer_from_file(data_path, resource_name=spec.get("name"))
    _check()
    diff = diff_schemas(baseline, new_schema)

    tenant_dir = _DEFAULT_TENANT_DIR if not tenant_id else tenant_id
    out_dir = (jobs_dir / tenant_dir / job_id).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    files: Dict[str, Any] = {}

    report = diff.to_dict()
    report["repo"] = spec.get("repo")
    report["head_sha"] = spec.get("head_sha")
    report["baseline"] = str(baseline_path)
    report["data"] = str(data_path)
    (out_dir / "drift_report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    files["drift_report.json"] = True
    (out_dir / "pr_body.md").write_text(
        generate_pr_markdown(diff), encoding="utf-8"
    )
    files["pr_body.md"] = True

    # Executable contract artifacts for the observed schema: a JSON
    # Schema document plus a self-contained unittest module consumers
    # can run against their own payloads. Best-effort.
    try:
        for name in write_contract_artifacts(new_schema, out_dir):
            files[name] = True
    except Exception:
        pass

    consumer_dir = spec.get("consumer_dir")
    patch_count = 0
    graph_edges_added = 0
    graph_edges: list = []
    contract_name = (
        spec.get("subscription") or spec.get("name") or spec.get("repo") or "default"
    )
    if consumer_dir:
        # Semantic dependency graph: which consumer files reference the
        # drifted fields. Scans original sources (consumer_dir is never
        # mutated), best-effort.
        try:
            graph_edges = extract_dependencies(
                Path(consumer_dir), contract_name, diff,
                consumer_repo=spec.get("consumer_repo") or spec.get("repo"),
            )
            if graph_edges:
                graph_edges_added = DependencyGraph(
                    jobs_dir / "registry.db"
                ).record_edges(graph_edges)
        except Exception:
            pass
        patches = patch_consumer_directory(consumer_dir, diff)
        patch_count = len(patches)
        patch_dir = out_dir / "patches"
        manifest = []
        for src, unified in patches.items():
            src_path = Path(src)
            try:
                rel = src_path.relative_to(Path(consumer_dir))
            except ValueError:
                rel = Path(src_path.name)
            target = patch_dir / (rel.as_posix() + ".patch")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(unified, encoding="utf-8")
            manifest.append({"file": rel.as_posix(), "patch": target.name})
            files[f"patches/{rel.as_posix()}.patch"] = True
        (patch_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        files["patches/manifest.json"] = True

        consumer_repo = spec.get("consumer_repo")
        github = spec.get("github")
        if spec.get("auto_pr") and consumer_repo and github and patches:
            _check()
            report["pull_request"] = _open_consumer_pr(
                consumer_dir, diff, patches, consumer_repo, github,
                spec, out_dir,
            )
            (out_dir / "drift_report.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )

    # Remediation handoff for the SelfHeal boundary: normalized spec of
    # what broke, which consumers are affected (from the dependency
    # graph), and what datapi already did. Best-effort.
    try:
        affected = sorted(
            {
                e["src_label"]
                for e in graph_edges
                if e.get("edge_kind") == "depends_on"
            }
        )
        handoff = build_remediation_handoff(
            diff,
            contract_name=str(contract_name),
            repo=spec.get("repo"),
            head_sha=spec.get("head_sha"),
            affected_files=affected,
            patch_count=patch_count,
            pull_request=report.get("pull_request"),
        )
        (out_dir / "remediation_handoff.json").write_text(
            json.dumps(handoff, indent=2) + "\n", encoding="utf-8"
        )
        files["remediation_handoff.json"] = True
    except Exception:
        pass

    if spec.get("update_baseline"):
        baseline_path.write_text(
            json.dumps(schema_to_dict(new_schema), indent=2) + "\n", encoding="utf-8"
        )

    # Contract intelligence: accumulate the observed schema version and the
    # drift outcome. Best-effort — registry failures never fail the job.
    try:
        intel = ContractRegistry(jobs_dir / "registry.db")
        intel.record_contract(
            contract_name, "schema", schema_to_dict(new_schema), source=spec.get("repo")
        )
        change_types: Dict[str, int] = {}
        for change in diff.changes:
            key = change.change_type.value if hasattr(change.change_type, "value") else str(change.change_type)
            change_types[key] = change_types.get(key, 0) + 1
        intel.record_event(
            contract_name,
            "drift",
            {
                "repo": spec.get("repo"),
                "head_sha": spec.get("head_sha"),
                "resource": diff.new_resource,
                "has_breaking_changes": diff.has_breaking_changes,
                "breaking": len(diff.breaking_changes),
                "non_breaking": len(diff.non_breaking_changes),
                "change_types": change_types,
                "fields": [
                    {
                        "name": c.field_name,
                        "change_type": c.change_type.value
                        if hasattr(c.change_type, "value")
                        else str(c.change_type),
                        "severity": c.severity.value
                        if hasattr(c.severity, "value")
                        else str(c.severity),
                    }
                    for c in diff.changes
                ],
                "patches": patch_count,
                "graph_edges": graph_edges_added,
                "pull_request": report.get("pull_request"),
            },
            job_id=job_id,
        )
    except Exception:
        pass

    return out_dir, files


def run_job_body(
    spec: Dict[str, Any],
    jobs_dir: Path,
    tenant_id: Optional[str],
    job_id: str,
    deadline: Optional[float],
    should_abort: Optional[Callable[[], bool]],
):
    if spec.get("kind") == "drift":
        return run_drift(spec, jobs_dir, tenant_id, job_id, deadline, should_abort)
    return build_project(spec, jobs_dir, tenant_id, job_id, deadline, should_abort)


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
        out_dir, files = run_job_body(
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


def _scan_subscription_graph(sub: Dict[str, Any], jobs_dir: Path) -> None:
    """Best-effort baseline dependency scan for a subscription.

    Scans ``consumer_dir`` sources for references to every baseline schema
    field so the dependency graph knows a consumer's footprint before the
    first drift event. Failures are swallowed — a bad path or schema must
    never fail a subscription write.
    """
    try:
        consumer_dir = sub.get("consumer_dir")
        baseline = sub.get("baseline")
        if not consumer_dir or not baseline:
            return
        baseline_path = Path(str(baseline))
        if not baseline_path.is_file():
            return
        schema = schema_from_dict(
            json.loads(baseline_path.read_text(encoding="utf-8"))
        )
        field_names = [f.name for f in getattr(schema, "fields", [])]
        if not field_names:
            return
        edges = extract_baseline_dependencies(
            Path(str(consumer_dir)),
            str(sub["id"]),
            field_names,
            consumer_repo=sub.get("consumer_repo") or sub.get("repo"),
        )
        if edges:
            DependencyGraph(jobs_dir / "registry.db").record_edges(edges)
    except Exception:
        pass


def make_handler(
    jobs_dir: Path,
    registry: JobRegistry,
    auth: Optional[TenantAuth] = None,
    scheduler=None,
    meter: Optional[UsageMeter] = None,
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD_BYTES,
    admin_key: Optional[Any] = None,
    subscriptions: Optional[SubscriptionStore] = None,
    webhook_secret: Optional[str] = None,
    artifact_ttl_seconds: Optional[float] = None,
    github_app_id: Optional[str] = None,
    github_app_key: Optional[str] = None,
):
    # admin_key may be a single token, a comma-separated list, or an
    # iterable — multiple digests allow zero-downtime rotation.
    if isinstance(admin_key, str):
        admin_keys = [k.strip() for k in admin_key.split(",") if k.strip()]
    elif admin_key is None:
        admin_keys = []
    else:
        admin_keys = [str(k).strip() for k in admin_key if str(k).strip()]
    admin_digests = {
        hashlib.sha256(k.encode("utf-8")).hexdigest() for k in admin_keys
    }

    class ServeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _foreign_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return False
            return urlparse(origin).hostname not in _LOOPBACK_HOSTNAMES

        def _admin_authorized(self) -> bool:
            if not admin_digests:
                return False
            authorization = self.headers.get("Authorization")
            if not authorization or not authorization.lower().startswith("bearer "):
                return False
            token = authorization.split(None, 1)[1].strip()
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
            return any(hmac.compare_digest(digest, d) for d in admin_digests)

        def _admin_gate(self) -> bool:
            """Handles /v1/admin/* requests; returns True if the request was routed."""
            if not self.path.startswith("/v1/admin/"):
                return False
            if not admin_digests or auth is None:
                self._send_json(404, {"detail": "not found"})
                return True
            if not self._admin_authorized():
                self._send_json(401, {"detail": "invalid or missing admin key"})
                return True
            if not auth.persistent:
                self._send_json(503, {"detail": "tenant store is not persistent; reload via --tenants"})
                return True
            return False

        def _caller_tenant(self) -> Optional[str]:
            """Tenant for this request; raises _Unauthorized via sentinel None+flag."""
            if auth is None:
                return None
            return auth.authenticate(self.headers.get("Authorization"))

        def _unauthorized(self) -> bool:
            return auth is not None and self._caller_tenant() is None

        def _audit(self, status: int) -> None:
            """Appends an audit entry for admin and webhook requests."""
            if not (
                self.path.startswith("/v1/admin/") or self.path.startswith("/v1/hooks/")
            ):
                return
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "ip": self.client_address[0],
                "method": self.command,
                "path": self.path,
                "status": status,
            }
            try:
                with open(jobs_dir / "audit.log", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
                pass  # audit must never break request handling

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            # Audit before writing the response so sequential clients see
            # entries in request order.
            self._audit(status)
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

        def _admin_dispatch(self, method: str) -> None:
            """Route /v1/admin/* requests; caller already passed _admin_gate."""
            path_only = self.path.split("?", 1)[0]
            rest = path_only[len("/v1/admin/"):]
            parts = rest.split("/")
            try:
                if method == "GET" and rest == "audit":
                    tail = 50
                    query = urlparse(self.path).query
                    for pair in query.split("&"):
                        if pair.startswith("tail="):
                            try:
                                tail = max(1, min(500, int(pair[5:])))
                            except ValueError:
                                pass
                    audit_path = jobs_dir / "audit.log"
                    entries = []
                    if audit_path.exists():
                        lines = audit_path.read_text(encoding="utf-8").splitlines()
                        for line in lines[-tail:]:
                            try:
                                entries.append(json.loads(line))
                            except json.JSONDecodeError:
                                continue
                    self._send_json(200, {"audit": entries})
                elif method == "GET" and rest == "tenants":
                    self._send_json(
                        200, {"tenants": [auth.describe(t) for t in sorted(auth.tenants)]}
                    )
                elif method == "GET" and rest == "subscriptions":
                    if subscriptions is None:
                        self._send_json(404, {"detail": "subscriptions not configured"})
                    else:
                        self._send_json(200, {"subscriptions": subscriptions.all()})
                elif (
                    method == "PUT"
                    and len(parts) == 2
                    and parts[0] == "subscriptions"
                ):
                    if subscriptions is None:
                        self._send_json(404, {"detail": "subscriptions not configured"})
                        return
                    payload = self._read_json_body()
                    if payload is None and (self.headers.get("Content-Length") or "0") != "0":
                        self._send_json(400, {"detail": "request body must be a JSON object"})
                        return
                    sub = dict(payload or {})
                    sub["id"] = parts[1]
                    sub.pop("last_sha", None)  # dedup state is server-managed
                    tenant_id = sub.get("tenant_id")
                    if tenant_id is not None and tenant_id not in auth.tenants:
                        self._send_json(422, {"detail": f"unknown tenant '{tenant_id}'"})
                        return
                    saved = subscriptions.upsert(sub)
                    _scan_subscription_graph(saved, jobs_dir)
                    self._send_json(200, {"subscription": saved})
                elif method == "POST" and rest == "gc":
                    if artifact_ttl_seconds is None:
                        self._send_json(409, {"detail": "artifact retention not configured (--retain-days)"})
                    else:
                        self._send_json(
                            200, gc_artifacts(jobs_dir, registry, artifact_ttl_seconds)
                        )
                elif (
                    method == "DELETE"
                    and len(parts) == 2
                    and parts[0] == "subscriptions"
                ):
                    if subscriptions is None:
                        self._send_json(404, {"detail": "subscriptions not configured"})
                        return
                    if not subscriptions.remove(parts[1]):
                        self._send_json(404, {"detail": "subscription not found"})
                    else:
                        self._send_json(200, {"deleted": parts[1]})
                elif method == "PUT" and len(parts) == 2 and parts[0] == "tenants":
                    payload = self._read_json_body()
                    if payload is None and (self.headers.get("Content-Length") or "0") != "0":
                        self._send_json(400, {"detail": "request body must be a JSON object"})
                        return
                    payload = payload or {}
                    tenant = auth.upsert_tenant(
                        parts[1],
                        name=payload.get("name"),
                        limits=payload.get("limits"),
                    )
                    self._send_json(200, {"tenant": tenant})
                elif (
                    method == "POST"
                    and len(parts) == 3
                    and parts[0] == "tenants"
                    and parts[2] == "keys"
                ):
                    payload = self._read_json_body() or {}
                    issued = auth.issue_key(parts[1], label=payload.get("label"))
                    self._send_json(201, issued)
                elif (
                    method == "DELETE"
                    and len(parts) == 4
                    and parts[0] == "tenants"
                    and parts[2] == "keys"
                ):
                    revoked = auth.revoke_key(parts[1], parts[3])
                    self._send_json(200, {"tenant_id": parts[1], "revoked": revoked})
                elif method == "GET" and rest == "intel/stats":
                    intel = ContractRegistry(jobs_dir / "registry.db")
                    self._send_json(200, {"stats": intel.stats()})
                elif method == "GET" and rest == "intel/contracts":
                    intel = ContractRegistry(jobs_dir / "registry.db")
                    self._send_json(200, {"contracts": intel.list_contracts()})
                elif method == "GET" and rest == "intel/events":
                    limit = 100
                    for pair in urlparse(self.path).query.split("&"):
                        if pair.startswith("limit="):
                            try:
                                limit = int(pair[6:])
                            except ValueError:
                                pass
                    intel = ContractRegistry(jobs_dir / "registry.db")
                    self._send_json(200, {"events": intel.events(limit=limit)})
                elif method == "GET" and rest == "intel/graph":
                    query = parse_qs(urlparse(self.path).query)
                    graph = DependencyGraph(jobs_dir / "registry.db")
                    self._send_json(
                        200,
                        {
                            "stats": graph.stats(),
                            "edges": graph.edges(
                                contract=(query.get("contract") or [None])[0],
                                field=(query.get("field") or [None])[0],
                                limit=int((query.get("limit") or ["500"])[0] or 500),
                            ),
                        },
                    )
                elif method == "GET" and rest == "intel/compatibility":
                    query = parse_qs(urlparse(self.path).query)
                    intel = CompatibilityIntel(jobs_dir / "registry.db")
                    contract = (query.get("contract") or [None])[0]
                    self._send_json(
                        200,
                        {
                            "summary": intel.summary(),
                            "contracts": intel.contract_scores(),
                            "fields": intel.field_risk(contract=contract),
                        },
                    )
                elif method == "GET" and rest == "intel/graph/impact":
                    query = parse_qs(urlparse(self.path).query)
                    contract = (query.get("contract") or [None])[0]
                    field = (query.get("field") or [None])[0]
                    if not contract or not field:
                        self._send_json(
                            422, {"detail": "contract and field query params are required"}
                        )
                        return
                    graph = DependencyGraph(jobs_dir / "registry.db")
                    self._send_json(
                        200,
                        {
                            "contract": contract,
                            "field": field,
                            "dependents": graph.dependents_of_field(contract, field),
                        },
                    )
                elif (
                    method == "GET"
                    and len(parts) == 4
                    and parts[0] == "intel"
                    and parts[1] == "contracts"
                ):
                    intel = ContractRegistry(jobs_dir / "registry.db")
                    if parts[3] == "versions":
                        self._send_json(
                            200, {"versions": intel.contract_versions(parts[2])}
                        )
                    elif parts[3] == "events":
                        self._send_json(200, {"events": intel.events(name=parts[2])})
                    else:
                        self._send_json(404, {"detail": "not found"})
                else:
                    self._send_json(404, {"detail": "not found"})
            except KeyError as exc:
                self._send_json(404, {"detail": str(exc)})
            except ValueError as exc:
                self._send_json(422, {"detail": str(exc)})

        def _admin_request(self, method: str) -> bool:
            """Returns True when the request targeted /v1/admin/* (response sent)."""
            if not self.path.startswith("/v1/admin/"):
                return False
            if self._admin_gate():
                return True
            self._admin_dispatch(method)
            return True

        def _github_hook(self) -> None:
            """Handles POST /v1/hooks/github: HMAC-verified push events."""
            if webhook_secret is None or subscriptions is None:
                self._send_json(404, {"detail": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send_json(400, {"detail": "webhook body requires a Content-Length"})
                return
            if length > 5_000_000:
                self._send_json(413, {"detail": "webhook body too large"})
                return
            body = self.rfile.read(length)
            signature = self.headers.get("X-Hub-Signature-256") or ""
            expected = "sha256=" + hmac.new(
                webhook_secret.encode("utf-8"), body, hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                self._send_json(401, {"detail": "invalid webhook signature"})
                return
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send_json(400, {"detail": "webhook body must be JSON"})
                return
            event = self.headers.get("X-GitHub-Event") or ""
            if event != "push":
                self._send_json(200, {"status": "ignored", "event": event})
                return
            repo = str((payload.get("repository") or {}).get("full_name") or "")
            after = str(payload.get("after") or "")
            if payload.get("deleted") or not repo:
                self._send_json(200, {"status": "ignored", "reason": "not a branch push"})
                return
            matched = subscriptions.for_repo(repo)
            if not matched:
                self._send_json(200, {"status": "ignored", "reason": "no subscriptions", "repo": repo})
                return
            enqueued = []
            for sub in matched:
                if subscriptions.is_processed(sub, after):
                    continue
                spec = {
                    "kind": "drift",
                    "subscription": sub["id"],
                    "baseline": sub["baseline"],
                    "data": sub["data"],
                    "name": sub.get("name"),
                    "repo": repo,
                    "head_sha": after,
                    "consumer_dir": sub.get("consumer_dir"),
                    "consumer_repo": sub.get("consumer_repo"),
                    "auto_pr": bool(sub.get("auto_pr")),
                    "pr_base": sub.get("pr_base"),
                    "update_baseline": bool(sub.get("update_baseline")),
                }
                if (
                    spec["auto_pr"]
                    and spec["consumer_repo"]
                    and github_app_id
                    and github_app_key
                ):
                    spec["github"] = {
                        "app_id": github_app_id,
                        "key_path": github_app_key,
                    }
                job = registry.create(spec, tenant_id=sub.get("tenant_id"))
                if scheduler is not None:
                    accepted = scheduler.submit(job)
                else:
                    threading.Thread(
                        target=run_generation, args=(job, jobs_dir, registry), daemon=True
                    ).start()
                    accepted = True
                if not accepted:
                    self._send_json(429, {"detail": "job queue is full; retry later", "jobs": enqueued})
                    return
                subscriptions.mark_processed(sub["id"], after)
                enqueued.append(job["job_id"])
            self._send_json(202, {"repo": repo, "head_sha": after, "jobs": enqueued})

        def do_GET(self):
            if self.path == "/healthz":
                self._send_json(200, {"status": "healthy", "service": "datapi-serve"})
                return
            if self._admin_request("GET"):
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
            if self._foreign_origin():
                self._send_json(403, {"detail": "cross-origin submissions are not allowed"})
                return
            if self._admin_request("POST"):
                return
            if self.path == "/v1/hooks/github":
                self._github_hook()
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

        def do_PUT(self):
            if self._foreign_origin():
                self._send_json(403, {"detail": "cross-origin submissions are not allowed"})
                return
            if not self._admin_request("PUT"):
                self._send_json(404, {"detail": "not found"})

        def do_DELETE(self):
            if self._foreign_origin():
                self._send_json(403, {"detail": "cross-origin submissions are not allowed"})
                return
            if not self._admin_request("DELETE"):
                self._send_json(404, {"detail": "not found"})

    return ServeHandler


def _wrap_tls(httpd: ThreadingHTTPServer, cert_path: str, key_path: str) -> None:
    """Wraps the server's listening socket in TLS (stdlib ssl)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)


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
    admin_key: Optional[Any] = None,
    subscriptions: Optional[SubscriptionStore] = None,
    webhook_secret: Optional[str] = None,
    retain_seconds: Optional[float] = None,
    gc_interval_seconds: float = 6 * 3600,
    shutdown_grace_seconds: float = 10.0,
    github_app_id: Optional[str] = None,
    github_app_key: Optional[str] = None,
    tls_cert: Optional[str] = None,
    tls_key: Optional[str] = None,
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
    if retain_seconds is not None:
        gc_artifacts(jobs_dir, registry, retain_seconds)

        def _gc_loop() -> None:
            while True:
                time.sleep(gc_interval_seconds)
                try:
                    gc_artifacts(jobs_dir, registry, retain_seconds)
                except Exception:
                    pass

        threading.Thread(target=_gc_loop, daemon=True).start()

    httpd = ThreadingHTTPServer(
        (host, port),
        make_handler(
            jobs_dir, registry, auth, scheduler, meter, max_upload_bytes,
            admin_key, subscriptions, webhook_secret, retain_seconds,
            github_app_id=github_app_id, github_app_key=github_app_key,
        ),
    )
    if tls_cert or tls_key:
        if not (tls_cert and tls_key):
            raise ValueError("--tls-cert and --tls-key must be set together")
        _wrap_tls(httpd, tls_cert, tls_key)
    if auth is not None:
        print(f"   Tenants:  {len(auth.tenants)} configured ({len(auth)} API keys)")
    if admin_key:
        if auth is not None and auth.persistent:
            print("   Admin:    /v1/admin/* enabled (tenant + key management)")
        else:
            print("   WARNING: --admin-key set but tenant store is not persistent; admin API disabled")
    if retain_seconds is not None:
        print(f"   Retention: artifacts older than {retain_seconds / 86400:g}d swept every {gc_interval_seconds / 3600:g}h")
    if host not in _LOOPBACK_HOSTNAMES:
        print(
            f"WARNING: binding to {host!r} exposes unauthenticated job "
            "submission on the network. The scaffold has no auth — "
            "keep it on 127.0.0.1 unless you know what you are doing."
        )
    print("\n🌐 datapi serve — local hosted-platform scaffold")
    scheme = "https" if tls_cert else "http"
    print(f"   URL:      {scheme}://{host}:{port}")
    print(f"   Jobs dir: {jobs_dir}")
    print("   POST /v1/generate  {'data': '/abs/path/data.csv', 'auth': true}")
    print("   GET  /v1/jobs/{id}  |  /v1/jobs  |  /healthz")
    print("   Press Ctrl+C to stop.\n")

    def _on_signal(signum, frame):
        # Raising KeyboardInterrupt lands in the except below; calling
        # httpd.shutdown() here would deadlock (handler shares the
        # serve_forever thread).
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print(f"\nShutting down ({shutdown_grace_seconds:g}s grace for in-flight jobs)...")
        scheduler.shutdown(shutdown_grace_seconds)
        httpd.server_close()
