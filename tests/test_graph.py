"""Semantic dependency graph: consumer file -> schema field edges."""

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from datapi.diff import ChangeType, FieldChange, SchemaDiff, Severity
from datapi.graph import (
    DependencyGraph,
    extract_baseline_dependencies,
    extract_dependencies,
)
from datapi.serve import JobRegistry, TenantAuth, make_handler, run_drift
from datapi.infer import infer_from_file
from datapi.subscriptions import schema_to_dict


def _diff(*changes: FieldChange) -> SchemaDiff:
    return SchemaDiff(
        old_resource="widget",
        new_resource="widget",
        changes=list(changes),
        has_breaking_changes=any(c.severity == Severity.BREAKING for c in changes),
    )


_REMOVED_NOTE = FieldChange(
    field_name="note",
    change_type=ChangeType.FIELD_REMOVED,
    severity=Severity.BREAKING,
    description="field removed",
)


class TestExtractDependencies(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.consumer = Path(self._tmp.name) / "consumer"
        self.consumer.mkdir()

    def _write(self, rel, text):
        path = self.consumer / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_detects_bracket_dot_and_key_references(self):
        self._write("client.py", 'a = row["note"]\nb = obj.note\nc = {"note": 1}\n')
        self._write("client.ts", 'const x = user.note;\n')
        self._write("README.md", 'note note note\n')  # non-source ignored
        edges = extract_dependencies(self.consumer, "sub-1", _diff(_REMOVED_NOTE))
        deps = {(e["src_label"], e["dst_label"]) for e in edges if e["edge_kind"] == "depends_on"}
        self.assertIn(("client.py", "note"), deps)
        self.assertIn(("client.ts", "note"), deps)
        self.assertEqual(len(deps), 2)  # one edge per file+field, deduped by pattern hits
        for e in edges:
            if e["edge_kind"] == "depends_on":
                self.assertEqual(e["dst_contract"], "sub-1")
                self.assertEqual(e["dst_kind"], "field")
                self.assertEqual(e["src_kind"], "consumer_file")

    def test_renamed_field_uses_old_name(self):
        diff = _diff(
            FieldChange(
                field_name="title",
                change_type=ChangeType.FIELD_RENAMED,
                severity=Severity.BREAKING,
                description="renamed",
                old_value="name",
                new_value="title",
            )
        )
        self._write("client.py", 'x = row["name"]\n')
        edges = extract_dependencies(self.consumer, "sub-1", diff)
        self.assertIn(
            ("client.py", "name"),
            {(e["src_label"], e["dst_label"]) for e in edges},
        )

    def test_baseline_scan_covers_all_fields(self):
        self._write("client.py", 'a = row["note"]\nb = row["id"]\n')
        self._write("other.py", 'c = obj.title\n')
        edges = extract_baseline_dependencies(
            self.consumer, "sub-1", ["note", "id", "title"], consumer_repo="acme/api"
        )
        deps = {
            (e["src_label"], e["dst_label"], e["evidence"].get("change_type"))
            for e in edges
            if e["edge_kind"] == "depends_on"
        }
        self.assertEqual(
            deps,
            {
                ("client.py", "note", "BASELINE"),
                ("client.py", "id", "BASELINE"),
                ("other.py", "title", "BASELINE"),
            },
        )
        consumes = [e for e in edges if e["edge_kind"] == "consumes"]
        self.assertEqual(len(consumes), 1)
        self.assertEqual(consumes[0]["src_label"], "acme/api")

    def test_no_candidates_or_missing_dir(self):
        self.assertEqual(extract_dependencies(self.consumer, "c", _diff()), [])
        self.assertEqual(
            extract_dependencies(self.consumer / "nope", "c", _diff(_REMOVED_NOTE)), []
        )

    def test_consumes_edge_with_repo(self):
        self._write("client.py", 'x = 1\n')
        edges = extract_dependencies(
            self.consumer, "sub-1", _diff(_REMOVED_NOTE), consumer_repo="acme/widgets"
        )
        consumes = [e for e in edges if e["edge_kind"] == "consumes"]
        self.assertEqual(len(consumes), 1)
        self.assertEqual(consumes[0]["src_label"], "acme/widgets")
        self.assertEqual(consumes[0]["dst_label"], "sub-1")


class TestDependencyGraphStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.graph = DependencyGraph(Path(self._tmp.name) / "registry.db")

    def _edge(self, **kw):
        base = {
            "src_kind": "consumer_file",
            "src_label": "client.py",
            "src_contract": "acme/widgets",
            "dst_kind": "field",
            "dst_label": "note",
            "dst_contract": "sub-1",
            "edge_kind": "depends_on",
            "evidence": {"change_type": "FIELD_REMOVED"},
        }
        base.update(kw)
        return base

    def test_record_idempotent_and_queries(self):
        self.assertEqual(self.graph.record_edges([self._edge()]), 1)
        self.assertEqual(self.graph.record_edges([self._edge()]), 0)  # dedup
        self.assertEqual(self.graph.dependents_of_field("sub-1", "note"), ["client.py"])
        self.assertEqual(self.graph.dependents_of_field("sub-1", "other"), [])
        stats = self.graph.stats()
        self.assertEqual(stats["edges"], 1)
        self.assertEqual(stats["consumer_files"], 1)

    def test_edges_filter(self):
        self.graph.record_edges(
            [
                self._edge(),
                self._edge(dst_label="name", dst_contract="sub-2"),
                self._edge(edge_kind="consumes", dst_kind="contract", dst_label="sub-1", dst_contract="sub-1"),
            ]
        )
        self.assertEqual(len(self.graph.edges(contract="sub-1")), 2)
        self.assertEqual(len(self.graph.edges(field="name")), 1)
        self.assertEqual(len(self.graph.edges()), 3)


class TestRunDriftBuildsGraph(unittest.TestCase):
    def test_drift_job_records_dependency_edges(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs_dir = root / "jobs"
            old_csv = root / "widgets_old.csv"
            old_csv.write_text("id,name,note\n1,Widget,hello\n")
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps(schema_to_dict(infer_from_file(old_csv))))
            new_csv = root / "widgets_new.csv"
            new_csv.write_text("id,name\n1,Widget\n")

            consumer = root / "consumer"
            consumer.mkdir()
            (consumer / "client.py").write_text('value = row["note"]\nother = 1\n')
            (consumer / "unrelated.py").write_text('x = "nothing here"\n')

            spec = {
                "kind": "drift",
                "subscription": "acme-widgets",
                "baseline": str(baseline),
                "data": str(new_csv),
                "repo": "acme/widgets-api",
                "consumer_dir": str(consumer),
                "consumer_repo": "acme/consumer-app",
                "head_sha": "sha42",
            }
            run_drift(spec, jobs_dir, "acme", "job-graph-1")

            graph = DependencyGraph(jobs_dir / "registry.db")
            self.assertEqual(
                graph.dependents_of_field("acme-widgets", "note"), ["client.py"]
            )
            consumes = [
                e for e in graph.edges(contract="acme-widgets") if e["edge_kind"] == "consumes"
            ]
            self.assertEqual(len(consumes), 1)
            self.assertEqual(consumes[0]["src_label"], "acme/consumer-app")


class TestAdminGraphEndpoints(unittest.TestCase):
    ADMIN = "adm_graph"

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        graph = DependencyGraph(cls.jobs_dir / "registry.db")
        graph.record_edges(
            [
                {
                    "src_kind": "consumer_file",
                    "src_label": "client.py",
                    "src_contract": "acme/widgets",
                    "dst_kind": "field",
                    "dst_label": "note",
                    "dst_contract": "sub-1",
                    "edge_kind": "depends_on",
                    "evidence": {},
                }
            ]
        )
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

    def test_graph_endpoints(self):
        self.assertEqual(self._get("/v1/admin/intel/graph")[0], 401)
        status, body = self._get("/v1/admin/intel/graph?contract=sub-1", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(body["stats"]["edges"], 1)
        self.assertEqual(body["edges"][0]["src_label"], "client.py")

        status, body = self._get(
            "/v1/admin/intel/graph/impact?contract=sub-1&field=note", token=self.ADMIN
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["dependents"], ["client.py"])

        status, _ = self._get("/v1/admin/intel/graph/impact?contract=sub-1", token=self.ADMIN)
        self.assertEqual(status, 422)


if __name__ == "__main__":
    unittest.main()
