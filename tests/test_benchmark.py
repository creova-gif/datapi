"""Tests for datapi.benchmark — the M4 self-benchmark harness."""

import json
import unittest

from datapi.benchmark import (
    MUTATIONS,
    SCENARIOS,
    format_benchmark_summary,
    run_benchmark,
)
from datapi.cli import build_parser


class TestBenchmarkReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_benchmark(runs=1, include_ts=False)

    def test_report_schema(self):
        r = self.report
        self.assertEqual(r["benchmark"], "datapi-self-m4")
        self.assertIn("generated_at", r)
        self.assertEqual(r["runs_per_scenario"], 1)
        self.assertFalse(r["typescript_enabled"])
        self.assertEqual(sorted(r["scenarios"]), sorted(SCENARIOS))
        for key in (
            "generation_total_ms_avg",
            "python_sdk_pass_rate_pct",
            "contract_violation_total",
            "breaking_detection",
            "consumer_patching",
        ):
            self.assertIn(key, r["metrics"])

    def test_generation_metrics_present(self):
        for sname in SCENARIOS:
            g = self.report["detail"]["generation"][sname]
            self.assertGreater(g["total_ms"], 0)
            self.assertGreater(g["artifacts"], 10)

    def test_python_sdk_reliability_perfect_on_fixtures(self):
        for v in self.report["detail"]["contract_and_sdk"].values():
            self.assertTrue(v["python_sdk_ok"], v["python_failed"])
            self.assertEqual(v["contract_violations"], 0)

    def test_drift_detection_covers_all_cases(self):
        drift = self.report["detail"]["drift_detection"]
        self.assertEqual(drift["total_cases"], len(SCENARIOS) * len(MUTATIONS))
        # All expected change types are detected on synthetic fixtures.
        self.assertEqual(drift["change_type_recall_pct"], 100.0)
        self.assertEqual(drift["breaking_recall_pct"], 100.0)

    def test_consumer_patching_metrics(self):
        patching = self.report["detail"]["consumer_patching"]
        self.assertEqual(patching["patch_rate_pct"], 100.0)
        self.assertEqual(patching["patched_syntax_ok_pct"], 100.0)
        for f in patching["files"]:
            self.assertTrue(f["patched"])
            self.assertTrue(f["syntax_ok"])

    def test_typescript_skipped_without_flag(self):
        # include_ts=False -> no ts metrics, marked skipped.
        self.assertTrue(self.report["metrics"]["typescript_sdk_skipped"])
        self.assertIsNone(self.report["metrics"]["typescript_sdk_pass_rate_pct"])

    def test_summary_renders(self):
        text = format_benchmark_summary(self.report)
        self.assertIn("Datapi self-benchmark", text)
        self.assertIn("python SDK pass rate", text)
        self.assertIn("typescript SDK: skipped", text)
        self.assertIn("Breaking-change detection", text)
        # Honest labeling is mandatory.
        self.assertIn("not a competitive benchmark", text)

    def test_report_is_json_serializable(self):
        json.dumps(self.report)


class TestBenchmarkParser(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_benchmark_defaults(self):
        args = self.parser.parse_args(["benchmark"])
        self.assertEqual(args.runs, 3)
        self.assertIsNone(args.out)
        self.assertFalse(args.no_ts)

    def test_benchmark_flags(self):
        args = self.parser.parse_args(
            ["benchmark", "--runs", "5", "--out", "r.json", "--no-ts"]
        )
        self.assertEqual(args.runs, 5)
        self.assertEqual(args.out, "r.json")
        self.assertTrue(args.no_ts)


if __name__ == "__main__":
    unittest.main()
