"""CLI flag parsing tests for datapi subcommands."""

import unittest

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


if __name__ == "__main__":
    unittest.main()
