"""Smoke tests for the OAR bootstrap CLI (OAR-01).

Offline and synthetic only: no network, no OneDev, no LLM gateway.
"""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import oar
from oar.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]


class CliTest(unittest.TestCase):
    def run_main(self, argv):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(argv)
        return code, stdout.getvalue()

    def test_no_args_prints_help_and_succeeds(self):
        code, out = self.run_main([])
        self.assertEqual(code, 0)
        self.assertIn("usage: oar", out)
        self.assertIn("--version", out)
        self.assertIn("onedev-probe", out)
        self.assertIn("git-diff", out)
        self.assertIn("doctor", out)
        self.assertIn("diagnostics-demo", out)
        self.assertIn("validate-result", out)
        self.assertIn("knowledge-load", out)
        self.assertIn("skill-catalog", out)
        self.assertIn("skill-load", out)
        self.assertIn("review", out)

    def test_help(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("usage: oar", stdout.getvalue())

    def test_version(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(stdout.getvalue().strip(), f"oar {oar.__version__}")

    def test_unknown_argument_is_rejected(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            main(["--no-such-option"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("unrecognized arguments", stderr.getvalue())

    def test_no_speculative_subcommands(self):
        # Unknown future commands stay rejected; review/validate-result exist.
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            main(["publish-merge"])
        self.assertEqual(ctx.exception.code, 2)


class ModuleEntryPointTest(unittest.TestCase):
    def run_module(self, *args):
        env = dict(os.environ)
        src = str(REPO_ROOT / "src")
        env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-m", "oar", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            env=env,
            timeout=30,
        )

    def test_python_m_oar_help(self):
        result = self.run_module("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: oar", result.stdout)

    def test_python_m_oar_version(self):
        result = self.run_module("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"oar {oar.__version__}")


class PackagingTest(unittest.TestCase):
    def test_pyproject_declares_no_runtime_dependencies(self):
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.10: no tomllib in stdlib
            self.skipTest("tomllib unavailable on Python 3.10")
        with open(REPO_ROOT / "pyproject.toml", "rb") as fh:
            project = tomllib.load(fh)["project"]
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["requires-python"], ">=3.6.8")
        self.assertEqual(project["scripts"]["oar"], "oar.cli:main")


if __name__ == "__main__":
    unittest.main()
