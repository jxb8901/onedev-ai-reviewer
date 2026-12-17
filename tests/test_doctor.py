"""OAR-11 doctor suite tests. Offline / synthetic only."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.doctor import (
    check_onedev,
    check_prerequisites,
    run_doctor_suite,
)


class DoctorSuiteTests(unittest.TestCase):
    def test_default_suite_offline_ok(self) -> None:
        report = run_doctor_suite()
        self.assertTrue(report.ok)
        names = [c.name for c in report.checks]
        self.assertEqual(names, ["prereq", "config", "llm", "onedev"])
        onedev = report.checks[-1]
        self.assertTrue(onedev.skipped)

    def test_live_llm_fails_closed(self) -> None:
        report = run_doctor_suite(llm_mode="live", checks=("llm",))
        self.assertFalse(report.ok)
        self.assertIn("mode=unverified", report.checks[0].detail)

    def test_prereq_missing_git(self) -> None:
        result = check_prerequisites(git_executable="oar-git-does-not-exist")
        self.assertFalse(result.ok)

    def test_onedev_connect_uses_client(self) -> None:
        env = {
            "OAR_ONEDEV_URL": "https://onedev.example.invalid",
            "OAR_ONEDEV_USER": "bot",
            "OAR_ONEDEV_TOKEN": "synthetic-token",
        }
        with mock.patch("oar.doctor.OneDevClient") as client_cls:
            client_cls.return_value.get_server_version.return_value = "16.5.8"
            result = check_onedev(connect=True, environ=env)
        self.assertTrue(result.ok)
        self.assertFalse(result.skipped)
        self.assertIn("provisional", result.detail)
        client_cls.assert_called_once()

    def test_onedev_without_connect_skips(self) -> None:
        env = {
            "OAR_ONEDEV_URL": "https://onedev.example.invalid",
            "OAR_ONEDEV_USER": "bot",
            "OAR_ONEDEV_TOKEN": "synthetic-token",
        }
        result = check_onedev(connect=False, environ=env)
        self.assertTrue(result.skipped)
        self.assertIn("--connect", result.detail)


class DoctorCliSuiteTests(unittest.TestCase):
    def test_check_filter_and_connect_flag(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["doctor", "--check", "prereq", "--check", "config"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("check prereq:", text)
        self.assertIn("check config:", text)
        self.assertNotIn("check llm:", text)

    def test_config_file_round_trip(self) -> None:
        payload = {
            "version": 1,
            "default_model": "qwen",
            "models": {
                "qwen": {"enabled": True},
                "deepseek": {"enabled": True},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--config", str(path), "--model", "deepseek"])
            self.assertEqual(code, 0)
            self.assertIn("alias=deepseek", out.getvalue())


if __name__ == "__main__":
    unittest.main()
