"""
Contract intelligence registry for the datapi hosted control plane.

`ContractRegistry` is the accumulation layer of the platform's moat:
every drift job records the observed API contract (schema payload +
content digest) and an outcome event (breaking-change summary, consumer
patch count, pull-request result). Over time this builds per-contract
version history and cross-repo compatibility intelligence that no
stateless generator can replicate.

Storage is a stdlib SQLite database at ``<jobs-dir>/registry.db`` —
sibling to ``jobs.db`` and ``metering.db``. Recording is best-effort:
callers must never let registry failures fail a job.
"""

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class ContractRegistry:
    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS contracts (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        digest TEXT NOT NULL,
        payload TEXT NOT NULL,
        source TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_contracts_name ON contracts(name, id);
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        job_id TEXT,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_events_name ON events(name, id);
    """

    def __init__(self, db_path: Path):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(self._SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _digest(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _dumps(payload: Dict[str, Any]) -> str:
        return json.dumps(payload, indent=2, sort_keys=True)

    def record_contract(
        self,
        name: str,
        kind: str,
        payload: Dict[str, Any],
        source: Optional[str] = None,
    ) -> bool:
        """Stores a contract version; returns True only for a new digest.

        Repeated observations of an unchanged contract are deduplicated
        against the latest stored version, so history reflects real
        schema evolution rather than every webhook retry.
        """
        digest = self._digest(payload)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT digest FROM contracts WHERE name = ? ORDER BY id DESC LIMIT 1",
                (name,),
            ).fetchone()
            if row is not None and row["digest"] == digest:
                return False
            conn.execute(
                "INSERT INTO contracts (name, kind, digest, payload, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (name, kind, digest, self._dumps(payload), source, self._now()),
            )
        return True

    def record_event(
        self,
        name: str,
        kind: str,
        summary: Dict[str, Any],
        job_id: Optional[str] = None,
    ) -> int:
        """Appends an outcome event (drift report, PR result, ...) and
        returns the event id."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO events (name, job_id, kind, summary, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (name, job_id, kind, self._dumps(summary), self._now()),
            )
            return int(cur.lastrowid)

    def contract_versions(self, name: str) -> List[Dict[str, Any]]:
        """All recorded versions of a contract, oldest first."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, kind, digest, source, created_at FROM contracts"
                " WHERE name = ? ORDER BY id",
                (name,),
            ).fetchall()
        return [dict(r) for r in rows]

    def latest_contract(self, name: str) -> Optional[Dict[str, Any]]:
        """Latest contract version including its parsed payload."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, kind, digest, payload, source, created_at"
                " FROM contracts WHERE name = ? ORDER BY id DESC LIMIT 1",
                (name,),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["payload"] = json.loads(data["payload"])
        return data

    def list_contracts(self) -> List[Dict[str, Any]]:
        """One row per contract name with version count and latest digest."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT name, kind, COUNT(*) AS versions, MAX(id) AS latest_id"
                " FROM contracts GROUP BY name ORDER BY name"
            ).fetchall()
            out = []
            for r in rows:
                latest = conn.execute(
                    "SELECT digest, source, created_at FROM contracts WHERE id = ?",
                    (r["latest_id"],),
                ).fetchone()
                out.append(
                    {
                        "name": r["name"],
                        "kind": r["kind"],
                        "versions": r["versions"],
                        "latest_digest": latest["digest"] if latest else None,
                        "source": latest["source"] if latest else None,
                        "updated_at": latest["created_at"] if latest else None,
                    }
                )
        return out

    def events(self, name: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Recent outcome events, newest first."""
        limit = max(1, min(int(limit), 500))
        with self._lock, self._connect() as conn:
            if name is None:
                rows = conn.execute(
                    "SELECT id, name, job_id, kind, summary, created_at FROM events"
                    " ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, name, job_id, kind, summary, created_at FROM events"
                    " WHERE name = ? ORDER BY id DESC LIMIT ?",
                    (name, limit),
                ).fetchall()
        out = []
        for r in rows:
            data = dict(r)
            data["summary"] = json.loads(data["summary"])
            out.append(data)
        return out

    def stats(self) -> Dict[str, Any]:
        """Aggregate intelligence counters for dashboards and metering."""
        with self._lock, self._connect() as conn:
            contracts = conn.execute("SELECT COUNT(DISTINCT name) AS n FROM contracts").fetchone()["n"]
            versions = conn.execute("SELECT COUNT(*) AS n FROM contracts").fetchone()["n"]
            events = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
            breaking = conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE kind = 'drift'"
                " AND json_extract(summary, '$.has_breaking_changes') = 1"
            ).fetchone()["n"]
            prs = conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE kind = 'drift'"
                " AND json_extract(summary, '$.pull_request.status') = 'opened'"
            ).fetchone()["n"]
        return {
            "contracts": contracts,
            "versions": versions,
            "events": events,
            "drift_events_with_breaking_changes": breaking,
            "pull_requests_opened": prs,
        }
