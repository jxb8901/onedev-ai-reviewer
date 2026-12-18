"""OAR-11 doctor suite tests. Offline / synthetic only."""


import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.doctor import (
    _llm_check_detail,
    check_onedev,
    check_prerequisites,
    run_doctor_suite,
)
from oar.llm import DoctorReport, Usage


class DoctorSuiteTests(unittest.TestCase):
    def test_default_suite_offline_ok(self) -> None:
        report = run_doctor_suite(llm_mode="mock")
        self.assertTrue(report.ok)
        names = [c.name for c in report.checks]
        self.assertEqual(names, ["prereq", "config", "llm", "onedev"])
        onedev = report.checks[-1]
        self.assertTrue(onedev.skipped)

    def test_live_llm_fails_closed(self) -> None:
        report = run_doctor_suite(llm_mode="live", checks=("llm",))
        self.assertFalse(report.ok)
        detail = report.checks[0].detail
        self.assertIn("mode=live", detail)
        self.assertTrue(
            "credentials/config failed" in detail or "unverified" in detail,
            detail,
        )

    def test_suite_defaults_to_live_llm(self) -> None:
        report = run_doctor_suite(checks=("llm",))
        self.assertFalse(report.ok)
        self.assertIn("mode=live", report.checks[0].detail)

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
        self.assertIn("version=16.5.8", result.detail)
        self.assertIn("http_status=200", result.detail)
        self.assertIn("not full OneDev", result.detail)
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

    def test_connect_without_credentials_fails_closed(self) -> None:
        result = check_onedev(connect=True, environ={})
        self.assertFalse(result.ok)
        self.assertFalse(result.skipped)
        self.assertIn("connect requested", result.detail)

    def test_check_llm_resolves_config_and_rejects_unknown(self) -> None:
        report = run_doctor_suite(
            checks=("llm",), llm_mode="mock", explicit_model="nope"
        )
        self.assertFalse(report.ok)
        detail = " ".join(c.detail for c in report.checks)
        self.assertIn("nope", detail)
        self.assertIn("no fallback", detail)
        self.assertTrue(any(c.name == "config" and not c.ok for c in report.checks))

    def test_check_llm_rejects_disabled_alias(self) -> None:
        payload = {
            "version": 1,
            "default_model": "qwen",
            "models": {
                "qwen": {"enabled": True},
                "deepseek": {"enabled": False},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            report = run_doctor_suite(
                checks=("llm",),
                llm_mode="mock",
                config_path=str(path),
                explicit_model="deepseek",
            )
        self.assertFalse(report.ok)
        detail = " ".join(c.detail for c in report.checks)
        self.assertIn("disabled", detail)


class DoctorCliSuiteTests(unittest.TestCase):
    def test_check_filter_and_connect_flag(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(
                ["doctor", "--llm", "mock", "--check", "prereq", "--check", "config"]
            )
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
                code = main(
                    [
                        "doctor",
                        "--llm",
                        "mock",
                        "--config",
                        str(path),
                        "--model",
                        "deepseek",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("alias=deepseek", out.getvalue())

    def test_cli_connect_missing_credentials_exit_nonzero(self) -> None:
        import os

        out = io.StringIO()
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "OAR_ONEDEV_URL",
                "OAR_ONEDEV_USER",
                "OAR_ONEDEV_TOKEN",
            )
        }
        with redirect_stdout(out), mock.patch.dict(os.environ, env, clear=True):
            code = main(["doctor", "--llm", "mock", "--connect"])
        self.assertNotEqual(code, 0)
        self.assertIn("connect requested", out.getvalue())

    def test_cli_check_llm_unknown_alias_exit_2(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(
                ["doctor", "--llm", "mock", "--check", "llm", "--model", "nope"]
            )
        self.assertEqual(code, 2)
        self.assertIn("nope", out.getvalue())

    def test_onedev_connect_failure_includes_trusted_diagnostics(self) -> None:
        from oar.clients.onedev import OneDevError

        env = {
            "OAR_ONEDEV_URL": "https://onedev.example.invalid",
            "OAR_ONEDEV_USER": "bot",
            "OAR_ONEDEV_TOKEN": "synthetic-token",
        }
        err = OneDevError(
            "OneDev transport error for GET /version/server",
            stage="onedev_server_version",
            method="GET",
            path="/version/server",
            request_url="https://onedev.example.invalid/~api/version/server",
            tls_verify=True,
            cause=OSError("certificate verify failed synthetic-token"),
        )
        with mock.patch("oar.doctor.OneDevClient") as client_cls:
            client_cls.return_value.get_server_version.side_effect = err
            result = check_onedev(connect=True, environ=env, debug=True)
        self.assertFalse(result.ok)
        self.assertIn("stage=onedev_server_version", result.detail)
        self.assertIn("/version/server", result.detail)
        self.assertIn("tls_verify=True", result.detail)
        self.assertNotIn("synthetic-token", result.detail)
        self.assertIn("traceback:", result.detail)

    def test_doctor_reports_request_max_tokens(self) -> None:
        report = run_doctor_suite(checks=("llm",), llm_mode="mock")
        self.assertTrue(report.ok)
        self.assertIn("request_max_tokens=", report.checks[0].detail)

    def test_cli_doctor_default_llm_is_live(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["doctor", "--check", "llm"])
        self.assertEqual(code, 2)
        text = out.getvalue()
        self.assertIn("mode=live", text)
        self.assertNotIn("mode=mock", text)

    def test_cli_doctor_mock_exposes_usage_and_reasoning(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["doctor", "--llm", "mock", "--check", "llm"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("reasoning_present=", text)
        self.assertIn("usage_prompt_tokens=", text)
        self.assertIn("usage_completion_tokens=", text)
        self.assertIn("usage_total_tokens=", text)

    def test_llm_check_detail_escapes_identifiers_and_live_usage(self) -> None:
        report = DoctorReport(
            mode="live",
            ok=True,
            detail="probe ok",
            actual_model="model\nraw!value",
            request_id="req\x00id",
            finish_reason="stop\n",
            usage=Usage(),
            reasoning_present=False,
        )
        detail = _llm_check_detail(report)
        self.assertNotIn("\n", detail)
        self.assertNotIn("\x00", detail)
        self.assertIn("actual_model=model?raw?value", detail)
        self.assertIn("request_id=req?id", detail)
        self.assertIn("finish_reason=stop?", detail)
        self.assertIn("usage_total_tokens=unavailable", detail)
        self.assertIn("usage_prompt_tokens=unavailable", detail)
        self.assertIn("usage_completion_tokens=unavailable", detail)
        self.assertIn("reasoning_present=false", detail)

    def test_llm_check_detail_redacts_known_secrets(self) -> None:
        secret = "doctor-detail-secret-value"
        report = DoctorReport(
            mode="live",
            ok=False,
            detail="failed Authorization: Bearer {0}".format(secret),
            actual_model="m-{0}".format(secret),
            request_id="r-{0}".format(secret),
            finish_reason="error",
            usage=Usage(),
            trusted_diagnostic="cause token={0}".format(secret),
        )
        detail = _llm_check_detail(report, secrets_list=(secret,))
        self.assertNotIn(secret, detail)
        self.assertIn("***", detail)


if __name__ == "__main__":
    unittest.main()
