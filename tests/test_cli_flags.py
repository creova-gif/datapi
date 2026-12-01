"""CLI flag parsing tests for datapi subcommands."""

import tempfile
import unittest
from pathlib import Path

from datapi.cli import build_parser


class TestAuthFlagForms(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_generate_auth_bare_flag(self):
        args = self.parser.parse_args(["generate", "--data", "x.csv", "--auth"])
        self.assertEqual(args.auth, "api-key")

    def test_generate_auth_api_key_form(self):
        args = self.parser.parse_args(["generate", "--data", "x.csv", "--auth", "api-key"])
        self.assertEqual(args.auth, "api-key")

    def test_generate_auth_absent(self):
        args = self.parser.parse_args(["generate", "--data", "x.csv"])
        self.assertIsNone(args.auth)

    def test_generate_auth_rejects_unknown_scheme(self):
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["generate", "--data", "x.csv", "--auth", "jwt"])

    def test_deploy_auth_api_key_form(self):
        args = self.parser.parse_args(["deploy", "--auth", "api-key"])
        self.assertEqual(args.auth, "api-key")

    def test_deploy_auth_bare_flag(self):
        args = self.parser.parse_args(["deploy", "--auth"])
        self.assertEqual(args.auth, "api-key")


class TestDocsCommand(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()

    def test_docs_parses_defaults(self):
        args = self.parser.parse_args(["docs", "--data", "x.csv"])
        self.assertEqual(args.command, "docs")
        self.assertEqual(args.out, "./docs")
        self.assertFalse(args.open)

    def test_docs_writes_api_reference(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            csv_path = td / "items.csv"
            csv_path.write_text("id,name,price\n1,widget,9.99\n2,gadget,19.99\n")
            out_dir = td / "ref"
            args = self.parser.parse_args(
                ["docs", "--data", str(csv_path), "--out", str(out_dir)]
            )
            args.func(args)
            ref = out_dir / "api-reference.html"
            self.assertTrue(ref.exists())
            html = ref.read_text(encoding="utf-8")
            self.assertIn("/items", html)
            self.assertIn("<main", html)

    def test_docs_directory_input_covers_all_resources(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "a.csv").write_text("id,name\n1,x\n")
            (td / "b.csv").write_text("id,sku\n1,y\n")
            out_dir = td / "ref"
            args = self.parser.parse_args(
                ["docs", "--data", str(td), "--out", str(out_dir)]
            )
            args.func(args)
            html = (out_dir / "api-reference.html").read_text(encoding="utf-8")
            self.assertIn("/as", html)
            self.assertIn("/bs", html)


if __name__ == "__main__":
    unittest.main()
