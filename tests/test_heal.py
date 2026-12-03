"""Tests for `datapi heal` — the SelfHeal human-gated drift-repair command."""

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from datapi.cli import build_parser, cmd_heal


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


class TestHealParser(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_heal_requires_old_and_new(self):
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["heal"])
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["heal", "--old", "a.csv"])

    def test_heal_defaults(self):
        args = self.parser.parse_args(["heal", "--old", "a.csv", "--new", "b.csv"])
        self.assertEqual(args.old, "a.csv")
        self.assertEqual(args.new, "b.csv")
        self.assertIsNone(args.report)
        self.assertIsNone(args.consumer_dir)
        self.assertFalse(args.apply)

    def test_heal_apply_flag(self):
        args = self.parser.parse_args(
            ["heal", "-a", "a.csv", "-b", "b.csv", "--consumer-dir", "app", "--apply"]
        )
        self.assertTrue(args.apply)
        self.assertEqual(args.consumer_dir, "app")


class TestHealBehavior(unittest.TestCase):
    def _run(self, old: Path, new: Path, **kwargs):
        ns = argparse.Namespace(
            old=str(old),
            new=str(new),
            name=kwargs.get("name"),
            report=kwargs.get("report"),
            consumer_dir=kwargs.get("consumer_dir"),
            apply=kwargs.get("apply", False),
            handoff=kwargs.get("handoff"),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            try:
                cmd_heal(ns)
            except SystemExit as e:
                return e.code, buf.getvalue()
        return 0, buf.getvalue()

    def test_healthy_no_drift_exits_zero(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,name\n1,Widget\n2,Gadget\n")
            code, out = self._run(v1, v2)
            self.assertEqual(code, 0)
            self.assertIn("no schema drift", out)

    def test_breaking_drift_exits_two(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,price\n1,9.99\n")
            code, out = self._run(v1, v2)
            self.assertEqual(code, 2)
            self.assertIn("BREAKING", out)
            self.assertIn("Human review required", out)

    def test_report_written_as_json(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,name,price\n1,Widget,9.99\n")
            report = Path(d) / "drift.json"
            code, _ = self._run(v1, v2, report=str(report))
            self.assertTrue(report.exists())
            data = json.loads(report.read_text())
            self.assertIn("changes", data)
            self.assertTrue(data["has_breaking_changes"])
            self.assertEqual(code, 2)

    def test_consumer_dir_dry_run_stages_without_writing(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,label\n1,Widget\n")
            consumer = Path(d) / "consumer"
            consumer.mkdir()
            src = consumer / "client.py"
            original = 'name = "x"\n'
            _write(src, original)
            code, out = self._run(v1, v2, consumer_dir=str(consumer))
            self.assertEqual(code, 2)
            # Dry-run must not modify the file
            self.assertEqual(src.read_text(), original)

    def test_consumer_dir_apply_writes_patch(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,label\n1,Widget\n")
            consumer = Path(d) / "consumer"
            consumer.mkdir()
            src = consumer / "client.py"
            _write(src, 'name: str = ""\n')
            code, _ = self._run(v1, v2, consumer_dir=str(consumer), apply=True)
            self.assertEqual(code, 2)
            self.assertIn("[DEPRECATED] name", src.read_text())

    def test_report_written_even_when_healthy(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,name\n1,Widget\n2,Gadget\n")
            report = Path(d) / "drift.json"
            code, _ = self._run(v1, v2, report=str(report))
            self.assertEqual(code, 0)
            data = json.loads(report.read_text())
            self.assertEqual(data["changes"], [])
            self.assertFalse(data["has_breaking_changes"])

    def test_handoff_written_on_breaking_drift(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,price\n1,9.99\n")
            consumer = Path(d) / "consumer"
            consumer.mkdir()
            _write(consumer / "client.py", 'name = row["name"]\n')
            handoff = Path(d) / "handoff.json"
            code, out = self._run(
                v1, v2, consumer_dir=str(consumer), handoff=str(handoff)
            )
            self.assertEqual(code, 2)
            self.assertIn("Remediation handoff", out)
            spec = json.loads(handoff.read_text())
            self.assertEqual(spec["kind"], "schema-drift-remediation")
            self.assertTrue(spec["summary"]["has_breaking_changes"])
            self.assertEqual(spec["consumers"]["patch_count"], 1)
            self.assertIn("triage-breaking-changes", spec["remediation"]["recommended_actions"])

    def test_handoff_written_when_healthy(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,name\n1,Widget\n2,Gadget\n")
            handoff = Path(d) / "handoff.json"
            code, _ = self._run(v1, v2, handoff=str(handoff))
            self.assertEqual(code, 0)
            spec = json.loads(handoff.read_text())
            self.assertEqual(spec["changes"], [])
            self.assertEqual(spec["remediation"]["recommended_actions"], ["no-op"])

    def test_missing_consumer_dir_errors(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = _write(Path(d) / "v1.csv", "id,name\n1,Widget\n")
            v2 = _write(Path(d) / "v2.csv", "id,label\n1,Widget\n")
            code, out = self._run(v1, v2, consumer_dir=str(Path(d) / "nope"))
            self.assertEqual(code, 1)
            self.assertIn("does not exist", out)


if __name__ == "__main__":
    unittest.main()
