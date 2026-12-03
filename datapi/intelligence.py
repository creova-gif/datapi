"""
Compatibility intelligence over the accumulated contract registry.

`CompatibilityIntel` turns the raw material collected by drift jobs —
versioned contracts, outcome events, and dependency-graph edges — into
the scores and patterns that make datapi an intelligence platform:

- per-contract stability: drift frequency, breaking-change rate,
  consumer blast radius (dependent files), PR remediation rate;
- per-field risk: which schema fields break most often and how many
  consumer files depend on them;
- recurring patterns: dominant change types and repeat offenders.

Reads the same ``<jobs-dir>/registry.db`` as `ContractRegistry` and
`DependencyGraph`. All queries are read-only and bounded.
"""

from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from datapi.graph import DependencyGraph
from datapi.registry import ContractRegistry


class CompatibilityIntel:
    def __init__(self, db_path: Path):
        self._registry = ContractRegistry(db_path)
        self._graph = DependencyGraph(db_path)

    # -- per-contract stability -------------------------------------------

    def contract_scores(self, limit: int = 100) -> List[Dict[str, Any]]:
        """One score row per contract, sorted by breaking-event count."""
        events = self._registry.events(limit=1000)
        by_contract: Dict[str, List[Dict[str, Any]]] = {}
        for ev in events:
            by_contract.setdefault(ev["name"], []).append(ev)

        graph_edges = self._graph.edges(limit=1000)
        dependents_by_contract: Counter = Counter()
        for e in graph_edges:
            if e["edge_kind"] == "depends_on" and e.get("dst_contract"):
                dependents_by_contract[e["dst_contract"]] += 1

        versions = {c["name"]: c["versions"] for c in self._registry.list_contracts()}
        rows = []
        for name, evs in by_contract.items():
            drift = [e for e in evs if e["kind"] == "drift"]
            breaking = [e for e in drift if e["summary"].get("has_breaking_changes")]
            prs_opened = sum(
                1
                for e in drift
                if (e["summary"].get("pull_request") or {}).get("status") == "opened"
            )
            change_types: Counter = Counter()
            for e in drift:
                change_types.update(e["summary"].get("change_types") or {})
            rows.append(
                {
                    "name": name,
                    "versions": versions.get(name, 0),
                    "drift_events": len(drift),
                    "breaking_events": len(breaking),
                    "breaking_rate": round(len(breaking) / len(drift), 3) if drift else 0.0,
                    "pull_requests_opened": prs_opened,
                    "dependency_edges": dependents_by_contract.get(name, 0),
                    "top_change_types": dict(change_types.most_common(5)),
                }
            )
        rows.sort(key=lambda r: (-r["breaking_events"], -r["drift_events"], r["name"]))
        return rows[: max(1, min(int(limit), 500))]

    # -- per-field risk ----------------------------------------------------

    def field_risk(self, contract: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Fields ranked by breaking-change frequency and dependent count.

        Requires event summaries recorded with the ``fields`` detail
        (drift jobs after the M4 compatibility-intelligence release);
        older events contribute nothing here.
        """
        risk: Dict[tuple, Dict[str, Any]] = {}
        for ev in self._registry.events(name=contract, limit=1000):
            if ev["kind"] != "drift":
                continue
            for f in ev["summary"].get("fields") or []:
                if f.get("severity") != "BREAKING":
                    continue
                key = (ev["name"], f.get("name") or "?")
                slot = risk.setdefault(
                    key,
                    {
                        "contract": ev["name"],
                        "field": f.get("name"),
                        "breaks": 0,
                        "change_types": Counter(),
                        "last_seen": ev["created_at"],
                    },
                )
                slot["breaks"] += 1
                slot["change_types"][f.get("change_type") or "?"] += 1
                if ev["created_at"] > slot["last_seen"]:
                    slot["last_seen"] = ev["created_at"]

        rows = []
        for slot in risk.values():
            dependents = self._graph.dependents_of_field(slot["contract"], slot["field"])
            rows.append(
                {
                    "contract": slot["contract"],
                    "field": slot["field"],
                    "breaks": slot["breaks"],
                    "dependent_files": len(dependents),
                    "dependents": dependents[:20],
                    "top_change_types": dict(slot["change_types"].most_common(3)),
                    "last_seen": slot["last_seen"],
                }
            )
        rows.sort(key=lambda r: (-r["breaks"], -r["dependent_files"], r["contract"], r["field"]))
        return rows[: max(1, min(int(limit), 500))]

    # -- global summary ----------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        scores = self.contract_scores(limit=500)
        fields = self.field_risk(limit=500)
        change_types: Counter = Counter()
        for s in scores:
            change_types.update(s["top_change_types"])
        return {
            "contracts": len(scores),
            "total_breaking_events": sum(s["breaking_events"] for s in scores),
            "total_dependency_edges": sum(s["dependency_edges"] for s in scores),
            "top_change_types": dict(change_types.most_common(10)),
            "riskiest_fields": fields[:10],
            "riskiest_contracts": scores[:10],
        }
