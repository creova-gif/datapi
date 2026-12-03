"""
Semantic API dependency graph for the datapi intelligence layer.

`DependencyGraph` records which consumer source files reference which
schema fields, derived from real consumer code scanned during drift
jobs. Combined with the contract registry's versioned schemas and
drift events, it answers the questions that make datapi an intelligence
platform rather than a generator:

- which consumer files break if field ``X`` of contract ``C`` changes?
- which fields does consumer repo ``R`` actually depend on?
- which drift events touched the most-connected fields?

Storage shares ``<jobs-dir>/registry.db`` (own tables, same file) so a
single sqlite database holds contracts, events, and the graph.

Field-reference detection is heuristic: it mirrors the access patterns
`datapi.patcher` rewrites (``obj["field"]``, ``.field``, ``field:``
object keys). It is evidence of *reference*, not proof of semantics —
edges carry the diff evidence that motivated the scan.
"""

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx"}
_MAX_FILE_BYTES = 512 * 1024
_MAX_SCAN_FILES = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_edges (
    id INTEGER PRIMARY KEY,
    src_kind TEXT NOT NULL,
    src_label TEXT NOT NULL,
    src_contract TEXT,
    dst_kind TEXT NOT NULL,
    dst_label TEXT NOT NULL,
    dst_contract TEXT,
    edge_kind TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(src_kind, src_label, src_contract,
           dst_kind, dst_label, dst_contract, edge_kind)
);
CREATE INDEX IF NOT EXISTS idx_graph_dst ON graph_edges(dst_kind, dst_label, dst_contract);
CREATE INDEX IF NOT EXISTS idx_graph_src ON graph_edges(src_kind, src_label, src_contract);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ref_patterns(field: str) -> List["re.Pattern[str]"]:
    f = re.escape(field)
    q = r'["\x27]'  # quote char class without backslash-escape issues
    return [
        re.compile(r"\[\s*(" + q + r")" + f + r"\1\s*\]"),      # obj["field"]
        re.compile(r"(?<=\.)\b" + f + r"\b"),                    # obj.field / obj?.field
        re.compile(r"([{({,]\s*)" + q + r"?" + f + q + r"?(\s*[:=])"),  # { field: / (field=
    ]


def _candidate_fields(diff: Any) -> List[Tuple[str, str]]:
    """(consumer-visible name, change_type) pairs for fields in a diff."""
    out: List[Tuple[str, str]] = []
    seen = set()
    for c in diff.changes:
        ct = c.change_type.value if hasattr(c.change_type, "value") else str(c.change_type)
        names = [c.field_name]
        if isinstance(c.old_value, str) and c.old_value != c.field_name:
            names.append(c.old_value)
        for n in names:
            if n and n not in seen:
                seen.add(n)
                out.append((n, ct))
    return out


def _scan(
    consumer_dir: Path,
    contract_name: str,
    candidates: List[Tuple[str, str]],
    consumer_repo: Optional[str],
) -> List[Dict[str, Any]]:
    consumer_dir = Path(consumer_dir)
    edges: List[Dict[str, Any]] = []
    if not candidates or not consumer_dir.is_dir():
        return edges

    patterns = [(name, ct, _ref_patterns(name)) for name, ct in candidates]
    scanned = 0
    for path in sorted(consumer_dir.rglob("*")):
        if scanned >= _MAX_SCAN_FILES or not path.is_file():
            continue
        if path.suffix.lower() not in _SOURCE_SUFFIXES:
            continue
        try:
            if path.stat().st_size > _MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        try:
            rel = path.relative_to(consumer_dir).as_posix()
        except ValueError:
            rel = path.name
        for field, ct, pats in patterns:
            if any(p.search(text) for p in pats):
                edges.append(
                    {
                        "src_kind": "consumer_file",
                        "src_label": rel,
                        "src_contract": consumer_repo,
                        "dst_kind": "field",
                        "dst_label": field,
                        "dst_contract": contract_name,
                        "edge_kind": "depends_on",
                        "evidence": {"change_type": ct},
                    }
                )
    if consumer_repo:
        edges.append(
            {
                "src_kind": "consumer_repo",
                "src_label": consumer_repo,
                "src_contract": None,
                "dst_kind": "contract",
                "dst_label": contract_name,
                "dst_contract": contract_name,
                "edge_kind": "consumes",
                "evidence": {},
            }
        )
    return edges


def extract_dependencies(
    consumer_dir: Path,
    contract_name: str,
    diff: Any,
    consumer_repo: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Scans consumer sources for references to drifted schema fields.

    Returns edge dicts: ``consumer_file --depends_on--> field`` for each
    detected reference, plus one ``consumer_repo --consumes--> contract``
    edge. File paths are repo-relative posix strings.
    """
    return _scan(consumer_dir, contract_name, _candidate_fields(diff), consumer_repo)


def extract_baseline_dependencies(
    consumer_dir: Path,
    contract_name: str,
    field_names: List[str],
    consumer_repo: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Scans consumer sources for references to every baseline field.

    Used for proactive scans at subscription creation so the graph knows
    a consumer's dependencies before the first drift event. Field edges
    carry ``change_type: BASELINE`` evidence.
    """
    candidates = [(name, "BASELINE") for name in field_names if name]
    return _scan(consumer_dir, contract_name, candidates, consumer_repo)


class DependencyGraph:
    """SQLite-backed dependency graph sharing the registry database."""

    def __init__(self, db_path: Path):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def record_edges(self, edges: List[Dict[str, Any]]) -> int:
        """Inserts edges idempotently; returns count of new rows."""
        added = 0
        with self._lock, self._connect() as conn:
            for e in edges:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO graph_edges"
                    " (src_kind, src_label, src_contract, dst_kind, dst_label,"
                    "  dst_contract, edge_kind, evidence, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        e["src_kind"], e["src_label"], e.get("src_contract"),
                        e["dst_kind"], e["dst_label"], e.get("dst_contract"),
                        e["edge_kind"], json.dumps(e.get("evidence") or {}),
                        _now(),
                    ),
                )
                added += cur.rowcount
        return added

    def edges(
        self,
        contract: Optional[str] = None,
        field: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Edges filtered by contract (either endpoint) and field label."""
        limit = max(1, min(int(limit), 1000))
        clauses: List[str] = []
        params: List[Any] = []
        if contract is not None:
            clauses.append(
                "(src_contract = ? OR dst_contract = ? OR src_label = ? OR dst_label = ?)"
            )
            params.extend([contract, contract, contract, contract])
        if field is not None:
            clauses.append("dst_label = ?")
            params.append(field)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT src_kind, src_label, src_contract, dst_kind, dst_label,"
                " dst_contract, edge_kind, evidence, created_at FROM graph_edges"
                f" {where} ORDER BY id LIMIT ?",
                (*params, limit),
            ).fetchall()
        out = []
        for r in rows:
            data = dict(r)
            data["evidence"] = json.loads(data["evidence"])
            out.append(data)
        return out

    def dependents_of_field(self, contract: str, field: str) -> List[str]:
        """Consumer files with a depends_on edge to (contract, field)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT src_label FROM graph_edges"
                " WHERE edge_kind = 'depends_on' AND dst_kind = 'field'"
                " AND dst_contract = ? AND dst_label = ? ORDER BY src_label",
                (contract, field),
            ).fetchall()
        return [r["src_label"] for r in rows]

    def stats(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM graph_edges").fetchone()["n"]
            deps = conn.execute(
                "SELECT COUNT(*) AS n FROM graph_edges WHERE edge_kind = 'depends_on'"
            ).fetchone()["n"]
            contracts = conn.execute(
                "SELECT COUNT(DISTINCT dst_contract) AS n FROM graph_edges"
                " WHERE dst_contract IS NOT NULL"
            ).fetchone()["n"]
            files = conn.execute(
                "SELECT COUNT(DISTINCT src_label) AS n FROM graph_edges"
                " WHERE src_kind = 'consumer_file'"
            ).fetchone()["n"]
        return {
            "edges": total,
            "dependency_edges": deps,
            "contracts": contracts,
            "consumer_files": files,
        }
