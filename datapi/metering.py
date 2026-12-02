"""
Usage metering for the datapi hosted control plane.

`UsageMeter` records accepted generation jobs per tenant per UTC day in a
stdlib SQLite database (`<jobs-dir>/metering.db`). It answers two
questions for entitlements enforcement and billing later:

- how many jobs has this tenant submitted today?
- what are the tenant's plan limits?

Limits themselves live in the tenants config (`"limits"` key per tenant,
see `TenantAuth.limits`); the meter only counts.
"""

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class UsageMeter:
    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS usage_daily (
        tenant_id TEXT NOT NULL,
        day TEXT NOT NULL,
        jobs INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant_id, day)
    )
    """

    def __init__(self, db_path: Path):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute(self._SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _day() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _key(tenant_id: Optional[str]) -> str:
        return tenant_id or "_default"

    def record_job(self, tenant_id: Optional[str]) -> None:
        """Counts one accepted generation job for the tenant's current day."""
        key = self._key(tenant_id)
        day = self._day()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_daily (tenant_id, day, jobs) VALUES (?, ?, 1)"
                " ON CONFLICT (tenant_id, day) DO UPDATE SET jobs = jobs + 1",
                (key, day),
            )

    def jobs_on(self, tenant_id: Optional[str], day: Optional[str] = None) -> int:
        key = self._key(tenant_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT jobs FROM usage_daily WHERE tenant_id = ? AND day = ?",
                (key, day or self._day()),
            ).fetchone()
        return int(row["jobs"]) if row else 0

    def summary(self, tenant_id: Optional[str], limits: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {
            "tenant_id": self._key(tenant_id),
            "day": self._day(),
            "jobs_today": self.jobs_on(tenant_id),
            "limits": limits or {},
        }
