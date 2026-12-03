"""Compatibility intelligence: risk scores over registry + graph."""

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from datapi.graph import DependencyGraph
from datapi.intelligence import CompatibilityIntel
from datapi.infer import infer_from_file
from datapi.registry import ContractRegistry
from datapi.serve import JobRegistry, TenantAuth, make_handler, run_drift
from datapi.subscriptions import schema_to_dict


def _drift_event(name, breaking=True, fields=None, pr=None):
    return {
        "repo": "acme/widgets-api",
        "has_breaking_changes": breaking,
        "breaking": 1 if breaking else 0,
        "non_breaking": 0,
        "change_types": {"FIELD_REMOVED": 1} if breaking else {"FIELD_ADDED": 1},
        "fields": fields or [],
        "pull_request": pr,
    }


class TestCompatibilityIntel(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "registry.db"
        self.reg = ContractRegistry(self.db)
        self.graph = DependencyGraph(self.db)
        self.intel = CompatibilityIntel(self.db)

    def test_contract_scores(self):
        self.reg.record_contract("sub-a", "schema", {"v": 1})
        self.reg.record_contract("sub-a", "schema", {"v": 2})
        self.reg.record_contract("sub-b", "schema", {"v": 1})
        self.reg.record_event("sub-a", "drift", _drift_event("sub-a", pr={"status": "opened"}))
        self.reg.record_event("sub-a", "drift", _drift_event("sub-a", breaking=False))
        self.reg.record_event("sub-b", "drift", _drift_event("sub-b", breaking=False))
        self.graph.record_edges(
            [
                {
                    "src_kind": "consumer_file",
                    "src_label": "client.py",
                    "src_contract": "acme/app",
                    "dst_kind": "field",
                    "dst_label": "note",
                    "dst_contract": "sub-a",
                    "edge_kind": "depends_on",
                    "evidence": {},
                },
                {
                    "src_kind": "consumer_file",
                    "src_label": "other.py",
                    "src_contract": "acme/app",
                    "dst_kind": "field",
                    "dst_label": "note",
                    "dst_contract": "sub-a",
                    "edge_kind": "depends_on",
                    "evidence": {},
                },
            ]
        )
        scores = {s["name"]: s for s in self.intel.contract_scores()}
        self.assertEqual(scores["sub-a"]["drift_events"], 2)
        self.assertEqual(scores["sub-a"]["breaking_events"], 1)
        self.assertEqual(scores["sub-a"]["breaking_rate"], 0.5)
        self.assertEqual(scores["sub-a"]["versions"], 2)
        self.assertEqual(scores["sub-a"]["pull_requests_opened"], 1)
        self.assertEqual(scores["sub-a"]["dependency_edges"], 2)
        self.assertEqual(scores["sub-b"]["breaking_events"], 0)
        # Sorted by breaking events desc.
        self.assertEqual(self.intel.contract_scores()[0]["name"], "sub-a")

    def test_field_risk(self):
        fields = [
            {"name": "note", "change_type": "FIELD_REMOVED", "severity": "BREAKING"},
            {"name": "price", "change_type": "TYPE_CHANGED", "severity": "BREAKING"},
            {"name": "tag", "change_type": "FIELD_ADDED", "severity": "NON_BREAKING"},
        ]
        self.reg.record_event("sub-a", "drift", _drift_event("sub-a", fields=fields))
        self.reg.record_event(
            "sub-a",
            "drift",
            _drift_event(
                "sub-a",
                fields=[{"name": "note", "change_type": "FIELD_REMOVED", "severity": "BREAKING"}],
            ),
        )
        self.graph.record_edges(
            [
                {
                    "src_kind": "consumer_file",
                    "src_label": "client.py",
                    "src_contract": "acme/app",
                    "dst_kind": "field",
                    "dst_label": "note",
                    "dst_contract": "sub-a",
                    "edge_kind": "depends_on",
                    "evidence": {},
                }
            ]
        )
        risk = {r["field"]: r for r in self.intel.field_risk(contract="sub-a")}
        self.assertEqual(risk["note"]["breaks"], 2)
        self.assertEqual(risk["note"]["dependent_files"], 1)
        self.assertEqual(risk["note"]["dependents"], ["client.py"])
        self.assertEqual(risk["price"]["breaks"], 1)
        self.assertNotIn("tag", risk)  # non-breaking excluded

    def test_summary(self):
        self.reg.record_event("sub-a", "drift", _drift_event("sub-a"))
        summary = self.intel.summary()
        self.assertEqual(summary["contracts"], 1)
        self.assertEqual(summary["total_breaking_events"], 1)
        self.assertIn("top_change_types", summary)
        self.assertEqual(len(summary["riskiest_contracts"]), 1)


class TestDriftEventFieldDetail(unittest.TestCase):
    def test_run_drift_records_per_field_detail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs_dir = root / "jobs"
            old_csv = root / "old.csv"
            old_csv.write_text("id,note\n1,x\n")
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps(schema_to_dict(infer_from_file(old_csv))))
            new_csv = root / "new.csv"
            new_csv.write_text("id\n1\n")
            spec = {
                "kind": "drift",
                "subscription": "sub-x",
                "baseline": str(baseline),
                "data": str(new_csv),
                "repo": "acme/api",
                "head_sha": "s1",
            }
            run_drift(spec, jobs_dir, "acme", "job-f1")
            events = ContractRegistry(jobs_dir / "registry.db").events(name="sub-x")
            fields = events[0]["summary"]["fields"]
            self.assertTrue(
                any(f["name"] == "note" and f["severity"] == "BREAKING" for f in fields)
            )
            # And compatibility intel picks it up immediately.
            intel = CompatibilityIntel(jobs_dir / "registry.db")
            risk = intel.field_risk(contract="sub-x")
            self.assertEqual(risk[0]["field"], "note")
            self.assertEqual(risk[0]["breaks"], 1)


class TestAdminCompatibilityEndpoint(unittest.TestCase):
    ADMIN = "adm_compat"

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        reg = ContractRegistry(cls.jobs_dir / "registry.db")
        reg.record_event("sub-1", "drift", _drift_event("sub-1"))
        tenants_path = Path(cls._tmpdir.name) / "tenants.json"
        tenants_path.write_text(json.dumps({"tenants": {"acme": {"keys": ["dapi_acme"]}}}))
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                cls.jobs_dir,
                JobRegistry(),
                TenantAuth.load(tenants_path),
                admin_key=cls.ADMIN,
            ),
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _get(self, path, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def test_compatibility_endpoint(self):
        self.assertEqual(self._get("/v1/admin/intel/compatibility")[0], 401)
        status, body = self._get(
            "/v1/admin/intel/compatibility?contract=sub-1", token=self.ADMIN
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["total_breaking_events"], 1)
        self.assertEqual(body["contracts"][0]["name"], "sub-1")
        self.assertIn("fields", body)


if __name__ == "__main__":
    unittest.main()
