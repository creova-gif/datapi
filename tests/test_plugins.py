"""Plugin system tests: discovery, hooks, and CLI wiring."""

import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

from datapi.cli import build_parser
from datapi.plugins import (
    ENTRY_POINT_GROUP,
    apply_plan_hooks,
    load_plugins,
    plugin_label,
    run_generate_hooks,
)


PLUGIN_FILE = '''
name = "test-plugin"
version = "1.0.0"

def plan_hook(plan):
    plan.filter_fields.append("injected_by_plugin")

def generate_hook(plan, output_dir):
    path = output_dir / "plugin_marker.txt"
    path.write_text("plugin was here", encoding="utf-8")
    return ["plugin_marker.txt"]
'''

PLAN_HOOK_ONLY = '''
def plan_hook(plan):
    plan.title = "Plugin Renamed"
'''


def _make_csv(td: Path) -> Path:
    csv_path = td / "items.csv"
    csv_path.write_text("id,name\n1,widget\n", encoding="utf-8")
    return csv_path


class TestPluginLoading(unittest.TestCase):
    def test_load_plugin_from_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "myplugin.py"
            p.write_text(PLUGIN_FILE, encoding="utf-8")
            plugins = load_plugins([str(p)])
            self.assertEqual(len(plugins), 1)
            self.assertEqual(plugin_label(plugins[0]), "test-plugin")

    def test_load_plugin_from_dotted_module(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "plugmod.py"
            pkg.write_text(PLAN_HOOK_ONLY, encoding="utf-8")
            import sys

            sys.path.insert(0, td)
            try:
                plugins = load_plugins(["plugmod"])
            finally:
                sys.path.remove(td)
            self.assertEqual(len(plugins), 1)

    def test_missing_plugin_file_rejected(self):
        with self.assertRaises(ValueError):
            load_plugins(["/nonexistent/plugin.py"])

    def test_missing_dotted_module_rejected(self):
        with self.assertRaises(ValueError):
            load_plugins(["no.such.module.exists"])

    def test_entrypoint_plugins_discovered(self):
        fake_ep = mock.Mock()
        fake_ep.name = "ep-plugin"
        fake_ep.load.return_value = object()
        fake_eps = mock.Mock()
        fake_eps.select.return_value = [fake_ep]
        with mock.patch(
            "datapi.plugins.importlib.metadata.entry_points",
            return_value=fake_eps,
        ):
            plugins = load_plugins([])
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0][0], "ep-plugin")
        fake_eps.select.assert_called_once_with(group=ENTRY_POINT_GROUP)

    def test_entrypoint_load_failure_warns_and_skips(self):
        fake_ep = mock.Mock()
        fake_ep.name = "broken"
        fake_ep.load.side_effect = ImportError("boom")
        fake_eps = mock.Mock()
        fake_eps.select.return_value = [fake_ep]
        with mock.patch(
            "datapi.plugins.importlib.metadata.entry_points",
            return_value=fake_eps,
        ):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                plugins = load_plugins([])
        self.assertEqual(plugins, [])
        self.assertTrue(any("broken" in str(w.message) for w in caught))


class TestPluginHooks(unittest.TestCase):
    def test_plan_hook_mutates_plan(self):
        plan = mock.Mock()
        plan.filter_fields = []
        module = mock.Mock()
        module.plan_hook = lambda p: p.filter_fields.append("x")
        apply_plan_hooks(plan, [("t", module)])
        self.assertEqual(plan.filter_fields, ["x"])

    def test_generate_hook_emits_files(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            module = mock.Mock()
            def _hook(p, d):
                (Path(d) / "extra.txt").write_text("hi")
                return ["extra.txt"]

            module.generate_hook = _hook
            emitted = run_generate_hooks(mock.Mock(), out, [("t", module)])
            self.assertEqual(emitted, ["extra.txt"])
            self.assertTrue((out / "extra.txt").exists())


class TestGenerateWithPlugin(unittest.TestCase):
    def test_cli_plugin_emits_extra_artifact(self):
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            csv_path = _make_csv(td)
            plugin_path = td / "plugin.py"
            plugin_path.write_text(PLUGIN_FILE, encoding="utf-8")
            out_dir = td / "out"
            args = parser.parse_args(
                [
                    "generate",
                    "--data",
                    str(csv_path),
                    "--plugin",
                    str(plugin_path),
                    "--out",
                    str(out_dir),
                ]
            )
            args.func(args)
            self.assertTrue((out_dir / "plugin_marker.txt").exists())
            self.assertEqual(
                (out_dir / "plugin_marker.txt").read_text(), "plugin was here"
            )

    def test_cli_plugin_plan_hook_visible_in_output(self):
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            csv_path = _make_csv(td)
            plugin_path = td / "plugin.py"
            plugin_path.write_text(PLUGIN_FILE, encoding="utf-8")
            out_dir = td / "out"
            args = parser.parse_args(
                [
                    "generate",
                    "--data",
                    str(csv_path),
                    "--plugin",
                    str(plugin_path),
                    "--out",
                    str(out_dir),
                ]
            )
            args.func(args)
            main_py = (out_dir / "app" / "main.py").read_text(encoding="utf-8")
            self.assertIn("injected_by_plugin", main_py)


if __name__ == "__main__":
    unittest.main()
