"""
Isolated generation worker for ``datapi serve`` process-mode jobs.

Spawned as ``python -m datapi.jobworker`` by ``ProcessJobRunner`` (see
``datapi/jobqueue.py``). Reads a JSON payload from stdin::

    {"job_id": "...", "spec": {...}, "tenant_id": "..."|null,
     "jobs_dir": "/abs/path", "result_path": "/abs/path.json",
     "timeout_seconds": 300}

Runs the same infer -> plan -> generate pipeline as the in-process runner
and writes a result JSON to ``result_path``::

    {"status": "succeeded", "output_dir": "...", "files": [...]}
    {"status": "failed"|"timeout", "error": "..."}

Running in a separate OS process means the control plane can enforce a
real timeout: the parent kills the worker instead of relying on
cooperative deadline checks. ``timeout_seconds`` is still passed through
as a backstop deadline inside the worker for the orphaned-worker case.
"""

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

from datapi.serve import JobTimeoutError, run_job_body


def run_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Executes one job payload; returns the result dict (never raises)."""
    timeout = payload.get("timeout_seconds")
    deadline = time.monotonic() + timeout if timeout is not None else None
    try:
        out_dir, files = run_job_body(
            payload["spec"],
            Path(payload["jobs_dir"]),
            payload.get("tenant_id"),
            payload["job_id"],
            deadline=deadline,
            should_abort=None,
        )
        return {
            "status": "succeeded",
            "output_dir": str(out_dir),
            "files": sorted(files.keys()),
        }
    except JobTimeoutError as exc:
        return {"status": "timeout", "error": str(exc)}
    except Exception as exc:  # job boundary: report, don't crash silently
        return {"status": "failed", "error": str(exc)}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"datapi.jobworker: bad payload: {exc}", file=sys.stderr)
        return 2
    result = run_payload(payload)
    result_path = Path(payload["result_path"])
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
