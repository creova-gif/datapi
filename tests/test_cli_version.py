"""Version flag and distribution metadata tests."""

import subprocess
import sys
import unittest

from datapi import __version__
from datapi.cli import build_parser


class TestVersionFlag(unittest.TestCase):
    def test_version_flag_prints_version(self):
        proc = subprocess.run(
            [sys.executable, "-m", "datapi.cli", "--version"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn(__version__, proc.stdout)

    def test_parser_has_version_action(self):
        parser = build_parser()
        option_strings = [opt for a in parser._actions for opt in a.option_strings]
        self.assertIn("--version", option_strings)


if __name__ == "__main__":
    unittest.main()
