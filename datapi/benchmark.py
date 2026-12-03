"""Datapi self-benchmark harness (M4).

Measures the pipeline on **synthetic fixtures generated in-process** —
integration (generation) time, contract accuracy, generated-code
reliability (executable SDK roundtrips), breaking-change detection
accuracy, and consumer-patch safety. Results are honest self-metrics,
not competitive comparisons; run against real consumer repositories to
get production numbers.
"""

import ast
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from datapi.contractcheck import validate_records
from datapi.diff import ChangeType, diff_schemas
from datapi.generator import generate_project
from datapi.infer import infer_schema_from_records
from datapi.patcher import patch_consumer_directory
from datapi.planner import create_api_plan
from datapi.verify import _node_available, verify_contract, verify_typescript

# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------

SCENARIOS: Dict[str, List[Dict[str, Any]]] = {
    "products": [
        {"id": i, "name": f"Widget {i}", "price": 9.99 + i, "stock": 100 + i, "active": True}
        for i in range(1, 6)
    ],
    "orders": [
        {"id": i, "customer": f"cust-{i}", "total": 19.99 * i, "status": "paid" if i % 2 else "open"}
        for i in range(1, 6)
    ],
    "users": [
        {"id": i, "email": f"u{i}@example.com", "name": f"User {i}", "role": "admin" if i == 1 else "member"}
        for i in range(1, 6)
    ],
    "events": [
        {"id": i, "kind": "click" if i % 2 else "view", "payload": f"evt-{i}", "ts": 1700000000 + i}
        for i in range(1, 6)
    ],
}

# Each mutation: (description, expected_change_types, expected_breaking)
MUTATIONS: List[Tuple[str, Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]], List[str], bool]] = [
    (
        "remove_non_pk_field",
        lambda recs: [{k: v for k, v in r.items() if k != "name" and k != "customer" and k != "email" and k != "kind"} for r in recs],
        [ChangeType.FIELD_REMOVED.value],
        True,
    ),
    (
        "add_optional_field",
        # None on some rows -> inferred nullable -> genuinely optional.
        lambda recs: [{**r, "extra_note": (f"n{i}" if i % 2 else None)} for i, r in enumerate(recs, 1)],
        [ChangeType.FIELD_ADDED.value],
        False,
    ),
    (
        "type_change_int_to_str",
        lambda recs: [{**r, "id": f"id-{r['id']}"} for r in recs],
        [ChangeType.TYPE_CHANGED.value],
        True,
    ),
    (
        "pk_change",
        lambda recs: [{("uid" if k == "id" else k): v for k, v in r.items()} for r in recs],
        [ChangeType.FIELD_REMOVED.value, ChangeType.FIELD_ADDED.value, ChangeType.PRIMARY_KEY_CHANGED.value],
        True,
    ),
]

CONSUMER_PY = 'def show(row):\n    return row["{field}"]\n'
CONSUMER_TS = 'export function pick(row: any) {{\n  return row.{field};\n}}\n'


def _mean(xs: List[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _pct(part: int, whole: int) -> Optional[float]:
    return round(100.0 * part / whole, 1) if whole else None


def _time_generation(scenario: str, records: List[Dict[str, Any]], runs: int) -> Dict[str, Any]:
    """Times infer + plan + full project emit, averaged over ``runs``."""
    infer_ms, plan_ms, emit_ms = [], [], []
    artifacts = 0
    for _ in range(runs):
        t0 = time.perf_counter()
        schema = infer_schema_from_records(records, resource_name=singular(scenario))
        t1 = time.perf_counter()
        plan = create_api_plan(schema)
        t2 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="datapi-bench-") as td:
            generated = generate_project(plan, Path(td) / "out")
        t3 = time.perf_counter()
        infer_ms.append((t1 - t0) * 1000)
        plan_ms.append((t2 - t1) * 1000)
        emit_ms.append((t3 - t2) * 1000)
        artifacts = len(generated)
    return {
        "infer_ms": round(_mean(infer_ms), 2),
        "plan_ms": round(_mean(plan_ms), 2),
        "emit_ms": round(_mean(emit_ms), 2),
        "total_ms": round(_mean(infer_ms) + _mean(plan_ms) + _mean(emit_ms), 2),
        "artifacts": artifacts,
    }


def singular(name: str) -> str:
    return name.rstrip("s") or name


def _bench_contract_and_sdk(
    scenario: str, records: List[Dict[str, Any]], include_ts: bool
) -> Dict[str, Any]:
    schema = infer_schema_from_records(records, resource_name=singular(scenario))
    violations = validate_records(schema, records)
    py = verify_contract(schema, records)
    ts = verify_typescript(schema, records) if include_ts else {"skipped": True}
    return {
        "contract_violations": len(violations),
        "python_sdk_ok": py["ok"],
        "python_checks": len(py["checks"]),
        "python_failed": [c["name"] for c in py["checks"] if not c["ok"]],
        "typescript_sdk_ok": ts.get("ok") if not ts.get("skipped") else None,
        "typescript_skipped": bool(ts.get("skipped")),
        "typescript_failed": [c["name"] for c in ts.get("checks", []) if not c["ok"]],
    }


def _bench_drift_detection() -> Dict[str, Any]:
    """Runs every scenario x mutation; scores predicted vs expected."""
    cases = []
    tp = fp = fn = 0  # breaking-change detection confusion counts
    type_hits = type_total = 0
    for sname, records in SCENARIOS.items():
        old_schema = infer_schema_from_records(records, resource_name=singular(sname))
        for mut_desc, mutate, expected_types, expected_breaking in MUTATIONS:
            new_records = mutate(records)
            new_schema = infer_schema_from_records(new_records, resource_name=singular(sname))
            diff = diff_schemas(old_schema, new_schema)
            detected_types = {c.change_type.value for c in diff.changes}
            detected_breaking = diff.has_breaking_changes
            expected_set = set(expected_types)

            # Confusion counting on the breaking verdict.
            if detected_breaking and expected_breaking:
                tp += 1
            elif detected_breaking and not expected_breaking:
                fp += 1
            elif not detected_breaking and expected_breaking:
                fn += 1

            # Change-type recall: expected types actually detected.
            hits = len(expected_set & detected_types)
            type_hits += hits
            type_total += len(expected_set)

            cases.append(
                {
                    "scenario": sname,
                    "mutation": mut_desc,
                    "expected_breaking": expected_breaking,
                    "detected_breaking": detected_breaking,
                    "expected_types": sorted(expected_set),
                    "detected_types": sorted(detected_types),
                    "type_recall": round(hits / len(expected_set), 3) if expected_set else 1.0,
                }
            )
    precision = _pct(tp, tp + fp)
    recall = _pct(tp, tp + fn)
    f1 = (
        round(2 * precision * recall / (precision + recall), 1)
        if precision is not None and recall is not None and (precision + recall)
        else None
    )
    return {
        "cases": cases,
        "breaking_precision_pct": precision,
        "breaking_recall_pct": recall,
        "breaking_f1_pct": f1,
        "change_type_recall_pct": _pct(type_hits, type_total),
        "total_cases": len(cases),
    }


def _bench_consumer_patching() -> Dict[str, Any]:
    """Patches synthetic consumer sources against a field-removal diff."""
    records = SCENARIOS["products"]
    old_schema = infer_schema_from_records(records, resource_name="product")
    new_records = [{k: v for k, v in r.items() if k != "name"} for r in records]
    new_schema = infer_schema_from_records(new_records, resource_name="product")
    diff = diff_schemas(old_schema, new_schema)

    results = []
    with tempfile.TemporaryDirectory(prefix="datapi-bench-consumer-") as td:
        tdp = Path(td)
        (tdp / "client.py").write_text(CONSUMER_PY.format(field="name"))
        (tdp / "picker.ts").write_text(CONSUMER_TS.format(field="name"))
        patches = patch_consumer_directory(tdp, diff, apply=True)
        patched_paths = {Path(k).name for k in patches}
        for fname in ("client.py", "picker.ts"):
            src = (tdp / fname).read_text()
            try:
                if fname.endswith(".py"):
                    ast.parse(src)
                ok = True
            except SyntaxError:
                ok = False
            results.append({"file": fname, "patched": fname in patched_paths, "syntax_ok": ok})
    patched = sum(1 for r in results if r["patched"])
    syntax_ok = sum(1 for r in results if r["syntax_ok"])
    return {
        "files": results,
        "patch_rate_pct": _pct(patched, len(results)),
        "patched_syntax_ok_pct": _pct(syntax_ok, patched) if patched else None,
    }


def run_benchmark(runs: int = 3, include_ts: bool = True) -> Dict[str, Any]:
    """Runs the full self-benchmark and returns a JSON-serializable report."""
    generation = {}
    contract_sdk = {}
    for sname, records in SCENARIOS.items():
        generation[sname] = _time_generation(sname, records, runs)
        contract_sdk[sname] = _bench_contract_and_sdk(sname, records, include_ts)

    drift = _bench_drift_detection()
    patching = _bench_consumer_patching()

    total_ms = [g["total_ms"] for g in generation.values()]
    py_ok = sum(1 for v in contract_sdk.values() if v["python_sdk_ok"])
    ts_results = [v for v in contract_sdk.values() if v["typescript_sdk_ok"] is not None]
    ts_ok = sum(1 for v in ts_results if v["typescript_sdk_ok"])
    violations = sum(v["contract_violations"] for v in contract_sdk.values())

    metrics = {
        "generation_total_ms_avg": round(_mean(total_ms), 2),
        "generation_total_ms_max": round(max(total_ms), 2) if total_ms else 0.0,
        "artifacts_per_project": next(iter(generation.values()), {}).get("artifacts"),
        "python_sdk_pass_rate_pct": _pct(py_ok, len(contract_sdk)),
        "typescript_sdk_pass_rate_pct": _pct(ts_ok, len(ts_results)) if ts_results else None,
        "typescript_sdk_skipped": not bool(ts_results),
        "contract_violation_total": violations,
        "breaking_detection": {
            "precision_pct": drift["breaking_precision_pct"],
            "recall_pct": drift["breaking_recall_pct"],
            "f1_pct": drift["breaking_f1_pct"],
            "change_type_recall_pct": drift["change_type_recall_pct"],
        },
        "consumer_patching": {
            "patch_rate_pct": patching["patch_rate_pct"],
            "patched_syntax_ok_pct": patching["patched_syntax_ok_pct"],
        },
    }

    return {
        "benchmark": "datapi-self-m4",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "runs_per_scenario": runs,
        "typescript_enabled": include_ts and _node_available(),
        "scenarios": sorted(SCENARIOS),
        "metrics": metrics,
        "detail": {
            "generation": generation,
            "contract_and_sdk": contract_sdk,
            "drift_detection": drift,
            "consumer_patching": patching,
        },
        "notes": (
            "Synthetic in-process fixtures. Honest self-metrics for "
            "regression tracking — not a competitive benchmark. For "
            "production numbers, run generation/drift/verify against "
            "real consumer repositories."
        ),
    }


def format_benchmark_summary(report: Dict[str, Any]) -> str:
    """Renders a compact human-readable summary of a benchmark report."""
    m = report["metrics"]
    lines = [
        "📊 Datapi self-benchmark (synthetic fixtures)",
        f"   scenarios: {', '.join(report['scenarios'])}  runs/scenario: {report['runs_per_scenario']}",
        "",
        "   Integration (generation)",
        f"     avg total: {m['generation_total_ms_avg']} ms   max: {m['generation_total_ms_max']} ms   artifacts: {m['artifacts_per_project']}",
        "",
        "   Generated-code reliability",
        f"     python SDK pass rate: {m['python_sdk_pass_rate_pct']}%",
    ]
    if m["typescript_sdk_pass_rate_pct"] is not None:
        lines.append(f"     typescript SDK pass rate: {m['typescript_sdk_pass_rate_pct']}%")
    else:
        lines.append("     typescript SDK: skipped (node unavailable)")
    lines += [
        f"     contract violations on clean data: {m['contract_violation_total']}",
        "",
        "   Breaking-change detection",
        f"     precision: {m['breaking_detection']['precision_pct']}%   recall: {m['breaking_detection']['recall_pct']}%   F1: {m['breaking_detection']['f1_pct']}%   change-type recall: {m['breaking_detection']['change_type_recall_pct']}%",
        "",
        "   Consumer patching",
        f"     patch rate: {m['consumer_patching']['patch_rate_pct']}%   patched syntax OK: {m['consumer_patching']['patched_syntax_ok_pct']}%",
        "",
        "   " + report["notes"],
    ]
    return "\n".join(lines)
