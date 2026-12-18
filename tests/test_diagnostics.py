"""Synthetic tests for structured diagnostics (OAR-06).

Offline only: no OneDev, no gateway, no real credentials or prompts in
assertions beyond intentional redaction fixtures.
"""


import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.clients.git import GitError
from oar.clients.onedev import OneDevError
from oar.diagnostics import (
    SCENARIO_NAMES,
    CommitIdentity,
    CoverageInfo,
    DiagnosticSession,
    ExecutionStatus,
    build_scenario,
    display_identifier,
    ensure_no_sensitive,
    evidence_status,
    exit_code_for,
    format_cause_chain,
    format_log_line,
    new_run_id,
    parse_execution_status,
    redact_prompt_content,
    redact_secrets,
    safe_message,
    trusted_text,
    write_public_report,
)
from oar.llm import LLMHttpError


SECRET = "synth-token-not-real"
PROMPT = "SYSTEM: synthetic prompt body do-not-log"


class ExecutionStatusTest(unittest.TestCase):
    def test_exit_codes_distinguish_outcomes(self) -> None:
        self.assertEqual(exit_code_for(ExecutionStatus.COMPLETED), 0)
        self.assertEqual(exit_code_for(ExecutionStatus.INCOMPLETE), 1)
        self.assertEqual(exit_code_for(ExecutionStatus.FAILED), 2)
        self.assertEqual(exit_code_for(ExecutionStatus.STALE), 3)
        self.assertEqual(exit_code_for("FAILED"), 2)

    def test_unknown_status_rejected(self) -> None:
        with self.assertRaises(ValueError):
            exit_code_for("PARTIAL")

    def test_statuses_are_not_verdicts(self) -> None:
        # Verdicts belong to OAR-08; ensure we do not smuggle them here.
        names = {s.value for s in ExecutionStatus}
        self.assertEqual(
            names, {"COMPLETED", "INCOMPLETE", "FAILED", "STALE"}
        )
        for verdict in (
            "NO_FINDINGS",
            "CHANGES_SUGGESTED",
            "CHANGES_REQUIRED",
            "UNDETERMINED",
        ):
            self.assertNotIn(verdict, names)


class RedactionTest(unittest.TestCase):
    def test_redact_known_secrets(self) -> None:
        text = f"Authorization: Bearer {SECRET} ok"
        out = redact_secrets(text, [SECRET])
        self.assertNotIn(SECRET, out)
        self.assertIn("***", out)

    def test_redact_heuristic_bearer(self) -> None:
        text = "Authorization: Bearer abcdefghijklmnop"
        out = redact_secrets(text, [])
        self.assertNotIn("abcdefghijklmnop", out)

    def test_redact_authorization_basic_full_value(self) -> None:
        import base64

        from oar.diagnostics import expand_credential_secrets

        user = "synth-user"
        token = "synth-token-not-real-basic"
        encoded = base64.b64encode(
            "{0}:{1}".format(user, token).encode("utf-8")
        ).decode("ascii")
        # Heuristic alone must redact scheme+credential, not leave b64.
        heuristic = redact_secrets(
            "Authorization: Basic {0} nested".format(encoded), []
        )
        self.assertNotIn(encoded, heuristic)
        self.assertIn("Basic ***", heuristic)
        # Known-secret expansion covers raw + encoded forms.
        secrets = expand_credential_secrets(username=user, token=token)
        self.assertIn(encoded, secrets)
        reflected = (
            "cause Authorization: Basic {0} user={1} token={2}".format(
                encoded, user, token
            )
        )
        out = redact_secrets(reflected, secrets)
        self.assertNotIn(encoded, out)
        self.assertNotIn(token, out)
        self.assertNotIn(user, out)

    def test_redact_prompt_content(self) -> None:
        text = f"model said: {PROMPT}"
        out = redact_prompt_content(text, [PROMPT])
        self.assertNotIn(PROMPT, out)
        self.assertIn("<redacted_prompt>", out)

    def test_safe_message_strips_controls_and_bounds(self) -> None:
        raw = f"line1\nforged=1 token={SECRET} " + ("x" * 500)
        out = safe_message(raw, secrets_list=[SECRET], limit=80)
        self.assertNotIn("\n", out)
        self.assertNotIn(SECRET, out)
        self.assertLessEqual(len(out), 80)

    def test_display_identifier_escapes_forging(self) -> None:
        value = "run id\nforged=1"
        out = display_identifier(value)
        self.assertNotIn("\n", out)
        self.assertIn("?", out)


class SessionAndReportTest(unittest.TestCase):
    def test_new_run_id_opaque(self) -> None:
        a = new_run_id()
        b = new_run_id()
        self.assertTrue(a.startswith("oar-"))
        self.assertNotEqual(a, b)

    def test_completed_report_fields(self) -> None:
        session = DiagnosticSession(
            run_id="oar-test-1",
            identity=CommitIdentity(
                source_sha="a" * 40,
                target_sha="b" * 40,
                merge_base_sha="c" * 40,
            ),
            model="qwen",
            secrets_list=[SECRET],
            prompts=[PROMPT],
        )
        session.set_model(actual_model="qwen-mock", request_id="req-1")
        session.set_coverage(CoverageInfo(mandatory_complete=True))
        session.record_stage("config", ExecutionStatus.COMPLETED)
        session.record_stage(
            "llm",
            ExecutionStatus.COMPLETED,
            duration_ms=3,
            request_id="req-1",
        )
        report = session.finalize(status=ExecutionStatus.COMPLETED)
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(exit_code_for(report.status), 0)
        public = report.public_dict()
        self.assertEqual(public["run_id"], "oar-test-1")
        self.assertEqual(public["model"], "qwen")
        self.assertEqual(public["actual_model"], "qwen-mock")
        self.assertEqual(public["request_id"], "req-1")
        self.assertEqual(public["identity"]["source_sha_len"], 40)
        self.assertNotIn("source_sha", public["identity"])
        self.assertIsInstance(public["duration_ms"], int)
        self.assertEqual(len(public["stages"]), 2)

    def test_incomplete_from_coverage(self) -> None:
        session = DiagnosticSession(run_id="oar-test-2")
        session.set_coverage(
            CoverageInfo(
                mandatory_complete=False,
                truncated=True,
                omitted=("diff_truncated",),
            )
        )
        session.record_stage("git", ExecutionStatus.INCOMPLETE, message="truncated")
        report = session.finalize()
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(exit_code_for(report.status), 1)

    def test_cannot_force_completed_when_coverage_incomplete(self) -> None:
        session = DiagnosticSession(run_id="oar-test-3")
        session.set_coverage(
            CoverageInfo(mandatory_complete=False, omitted=("knowledge",))
        )
        session.record_stage("config", ExecutionStatus.COMPLETED)
        report = session.finalize(status=ExecutionStatus.COMPLETED)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)

    def test_finalize_completed_cannot_bypass_incomplete_stage(self) -> None:
        session = DiagnosticSession(run_id="oar-test-3b")
        session.set_coverage(CoverageInfo(mandatory_complete=True))
        session.record_stage("git", ExecutionStatus.INCOMPLETE, message="trunc")
        report = session.finalize(status=ExecutionStatus.COMPLETED)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)

    def test_finalize_completed_empty_stages_is_incomplete(self) -> None:
        session = DiagnosticSession(run_id="oar-test-3c")
        session.set_coverage(CoverageInfo(mandatory_complete=True))
        report = session.finalize(status=ExecutionStatus.COMPLETED)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)

    def test_default_coverage_incomplete_blocks_completed(self) -> None:
        # P1: mandatory_complete defaults False — stages alone cannot COMPLETE.
        session = DiagnosticSession(run_id="oar-test-3c2")
        session.record_stage("config", ExecutionStatus.COMPLETED, message="ok")
        report = session.finalize(status=ExecutionStatus.COMPLETED)
        self.assertFalse(session.coverage.mandatory_complete)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)

    def test_explicit_incomplete_cannot_mask_failed(self) -> None:
        session = DiagnosticSession(run_id="oar-test-3d")
        session.record_exception("llm", RuntimeError("boom"))
        report = session.finalize(status=ExecutionStatus.INCOMPLETE)
        self.assertEqual(report.status, ExecutionStatus.FAILED)

    def test_explicit_incomplete_cannot_mask_stale(self) -> None:
        session = DiagnosticSession(run_id="oar-test-3e")
        session.mark_stale("moved")
        report = session.finalize(status=ExecutionStatus.INCOMPLETE)
        self.assertEqual(report.status, ExecutionStatus.STALE)

    def test_failed_preserves_cause_type_and_redacts(self) -> None:
        session = DiagnosticSession(
            run_id="oar-test-4",
            secrets_list=[SECRET],
            prompts=[PROMPT],
        )
        try:
            raise RuntimeError(f"boom {SECRET} {PROMPT}")
        except RuntimeError as exc:
            wrapped = OneDevError(
                f"request failed token={SECRET}",
                stage="onedev_pr_get",
                http_status=503,
                method="GET",
                path="/pulls/1",
                cause=exc,
            )
            session.record_exception("onedev", wrapped)

        report = session.finalize()
        self.assertEqual(report.status, ExecutionStatus.FAILED)
        self.assertEqual(exit_code_for(report.status), 2)
        public = report.public_dict()
        ensure_no_sensitive(public, secrets_list=[SECRET], prompts=[PROMPT])
        stage = public["stages"][-1]
        self.assertEqual(stage["stage"], "onedev_pr_get")
        self.assertEqual(stage["http_status"], 503)
        self.assertEqual(stage["cause_type"], "OneDevError")
        self.assertNotIn(SECRET, stage["message"])
        self.assertNotIn(PROMPT, stage["message"])

        trusted = report.trusted_dict()
        self.assertIn("cause", trusted["stages"][-1])
        ensure_no_sensitive(
            trusted["stages"][-1]["cause"],
            secrets_list=[SECRET],
            prompts=[PROMPT],
        )
        # Cause chain preserved in trusted text (types), without secrets.
        self.assertIn("RuntimeError", trusted["stages"][-1]["cause"])
        self.assertIn("OneDevError", trusted["stages"][-1]["cause"])

    def test_stale_status_and_exit(self) -> None:
        session = DiagnosticSession(run_id="oar-test-5")
        session.record_stage("git", ExecutionStatus.COMPLETED)
        session.mark_stale("target moved")
        report = session.finalize()
        self.assertEqual(report.status, ExecutionStatus.STALE)
        self.assertEqual(exit_code_for(report.status), 3)

    def test_record_exception_reads_llm_and_git_attrs(self) -> None:
        session = DiagnosticSession(run_id="oar-test-6", model="qwen")
        llm_exc = LLMHttpError(
            "gateway HTTP error",
            run_id="oar-test-6",
            model="qwen",
            request_id="req-llm",
            http_status=502,
        )
        session.record_exception("llm", llm_exc)
        git_exc = GitError(
            "git failed",
            stage="unified_diff",
            git_exit_code=128,
            cause=OSError("synth"),
        )
        session.record_exception("git", git_exc)
        report = session.finalize()
        stages = report.public_dict()["stages"]
        self.assertEqual(stages[0]["http_status"], 502)
        self.assertEqual(stages[0]["request_id"], "req-llm")
        self.assertEqual(stages[1]["stage"], "unified_diff")
        self.assertEqual(stages[1]["extra"]["git_exit_code"], 128)
        trusted_git = report.trusted_dict()["stages"][1]
        # Git trusted_dict fields preserved (argv/repo/stderr) when present.
        self.assertEqual(trusted_git["extra"]["git_exit_code"], 128)
        self.assertIn("OSError", trusted_git["cause"])

    def test_coverage_and_extra_redaction(self) -> None:
        session = DiagnosticSession(
            run_id="oar-test-redact",
            secrets_list=[SECRET],
            prompts=[PROMPT],
        )
        session.set_coverage(
            CoverageInfo(
                mandatory_complete=False,
                omitted=(f"skip-{SECRET}", PROMPT),
                detail=f"missing {SECRET} and {PROMPT}",
            )
        )
        session.record_stage(
            "git",
            ExecutionStatus.INCOMPLETE,
            message="ok",
            extra={
                "truncated": True,
                "path": f"/x/{SECRET}",
                "evil key": SECRET,
                "not_allowed": SECRET,
            },
        )
        report = session.finalize()
        public = report.public_dict()
        ensure_no_sensitive(public, secrets_list=[SECRET], prompts=[PROMPT])
        ensure_no_sensitive(
            report.console_summary(), secrets_list=[SECRET], prompts=[PROMPT]
        )
        self.assertNotIn("evil key", public["stages"][0].get("extra", {}))
        self.assertNotIn("not_allowed", public["stages"][0].get("extra", {}))
        self.assertTrue(public["stages"][0]["extra"]["truncated"])
        trusted = report.trusted_dict()
        ensure_no_sensitive(trusted, secrets_list=[SECRET], prompts=[PROMPT])
        # Legitimate model/request kept exact when clean.
        session2 = DiagnosticSession(run_id="oar-clean", model="qwen")
        session2.set_model(request_id="req-exact-1")
        session2.record_stage("config", ExecutionStatus.COMPLETED)
        session2.set_coverage(CoverageInfo(mandatory_complete=True))
        clean = session2.finalize()
        self.assertEqual(clean.trusted_dict()["model"], "qwen")
        self.assertEqual(clean.trusted_dict()["request_id"], "req-exact-1")

    def test_cause_cycle_guarded(self) -> None:
        a = RuntimeError("a")
        b = RuntimeError("b")
        a.__cause__ = b
        b.__cause__ = a
        text = format_cause_chain(a)
        self.assertIn("cause cycle", text)

    def test_trusted_text_preserves_newlines(self) -> None:
        raw = f"line1\nline2 token={SECRET}\nline3"
        out = trusted_text(raw, secrets_list=[SECRET], limit=200)
        self.assertIn("\n", out)
        self.assertNotIn(SECRET, out)
        self.assertIn("line1", out)
        self.assertIn("line3", out)
        # Public safe_message still flattens.
        flat = safe_message(raw, secrets_list=[SECRET], limit=200)
        self.assertNotIn("\n", flat)

    def test_sha_prefix_redacts_before_truncation(self) -> None:
        # Secret as full "SHA" would otherwise leak via first 7 chars.
        identity = CommitIdentity(source_sha=SECRET + "aaaaaaaa")
        public = identity.public_dict(secrets_list=[SECRET])
        self.assertNotIn(SECRET[:7], public["source_sha_prefix"])
        self.assertNotIn(SECRET, public["source_sha_prefix"])

    def test_mapping_log_line_escapes_status(self) -> None:
        line = format_log_line(
            {"run_id": "run-1", "status": "FAILED\nforged=1"}, level="INFO"
        )
        self.assertNotIn("\n", line)
        self.assertIn("status=FAILED?forged?1", line)

    def test_parse_execution_status_rejects_unknown(self) -> None:
        with self.assertRaises(ValueError):
            parse_execution_status("PARTIAL")

    def test_public_json_roundtrip_file(self) -> None:
        report = build_scenario("failed", secret=SECRET, prompt=PROMPT)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "diag.json"
            write_public_report(report, path)
            data = json.loads(path.read_text(encoding="utf-8"))
        ensure_no_sensitive(data, secrets_list=[SECRET], prompts=[PROMPT])
        self.assertEqual(data["status"], "FAILED")
        self.assertEqual(data["exit_code"], 2)

    def test_log_line_has_no_secret(self) -> None:
        report = build_scenario("failed", secret=SECRET, prompt=PROMPT)
        line = format_log_line(report, level="ERROR")
        self.assertTrue(line.startswith("oar[ERROR] "))
        self.assertNotIn(SECRET, line)
        self.assertNotIn(PROMPT, line)


class ScenarioMatrixTest(unittest.TestCase):
    def test_each_scenario_status_and_redaction(self) -> None:
        expected = {
            "completed": (ExecutionStatus.COMPLETED, 0),
            "incomplete": (ExecutionStatus.INCOMPLETE, 1),
            "failed": (ExecutionStatus.FAILED, 2),
            "stale": (ExecutionStatus.STALE, 3),
        }
        self.assertEqual(set(SCENARIO_NAMES), set(expected))
        for name, (status, code) in expected.items():
            with self.subTest(name=name):
                report = build_scenario(name, secret=SECRET, prompt=PROMPT)
                self.assertEqual(report.status, status)
                self.assertEqual(exit_code_for(report.status), code)
                public = report.public_dict()
                ensure_no_sensitive(
                    public, secrets_list=[SECRET], prompts=[PROMPT]
                )
                # Full SHAs absent from public identity.
                self.assertNotIn("source_sha", public["identity"])
                self.assertIn("run_id", public)
                self.assertIn("stages", public)
                self.assertIn("coverage", public)


class FailureStageMatrixTest(unittest.TestCase):
    """Acceptance: test each failure stage with preserved cause."""

    STAGES = (
        "config",
        "onedev",
        "git",
        "llm",
        "context",
        "validate",
        "publish",
        "stale_check",
    )

    def test_each_stage_failure(self) -> None:
        for stage in self.STAGES:
            with self.subTest(stage=stage):
                session = DiagnosticSession(
                    run_id=f"oar-stage-{stage}",
                    secrets_list=[SECRET],
                    prompts=[PROMPT],
                )
                if stage == "stale_check":
                    session.mark_stale(f"stale with {SECRET}")
                    report = session.finalize()
                    self.assertEqual(report.status, ExecutionStatus.STALE)
                else:
                    exc = RuntimeError(f"{stage} failed {SECRET} {PROMPT}")
                    session.record_exception(stage, exc, message=str(exc))
                    report = session.finalize()
                    self.assertEqual(report.status, ExecutionStatus.FAILED)
                public = report.public_dict()
                ensure_no_sensitive(
                    public, secrets_list=[SECRET], prompts=[PROMPT]
                )
                self.assertEqual(public["stages"][-1]["stage"], stage)
                if stage == "stale_check":
                    self.assertEqual(public["stages"][-1]["status"], "STALE")
                    self.assertNotIn(SECRET, public["stages"][-1]["message"])
                else:
                    self.assertIsNotNone(public["stages"][-1]["cause_type"])


class DiagnosticsCliTest(unittest.TestCase):
    def run_main(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_help_lists_command(self) -> None:
        code, out, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.assertIn("diagnostics-demo", out)

    def test_scenarios_exit_codes(self) -> None:
        for name, code in (
            ("completed", 0),
            ("incomplete", 1),
            ("failed", 2),
            ("stale", 3),
        ):
            with self.subTest(name=name):
                rc, out, _ = self.run_main(
                    ["diagnostics-demo", "--scenario", name, "--json"]
                )
                self.assertEqual(rc, code)
                self.assertNotIn(SECRET, out)
                self.assertNotIn(PROMPT, out)
                # JSON blob present and parseable.
                json_start = out.index("{")
                payload = json.loads(out[json_start:])
                self.assertEqual(payload["status"], name.upper())
                self.assertEqual(payload["exit_code"], code)

    def test_output_file_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.json"
            rc, out, _ = self.run_main(
                [
                    "diagnostics-demo",
                    "--scenario",
                    "failed",
                    "--output",
                    str(path),
                ]
            )
            self.assertEqual(rc, 2)
            self.assertIn("wrote_sanitized_report=", out)
            data = json.loads(path.read_text(encoding="utf-8"))
            ensure_no_sensitive(data, secrets_list=[SECRET], prompts=[PROMPT])

    def test_output_oserror_exits_2(self) -> None:
        with mock.patch(
            "oar.cli.write_public_report", side_effect=OSError("disk full")
        ):
            rc, _, err = self.run_main(
                [
                    "diagnostics-demo",
                    "--scenario",
                    "completed",
                    "--output",
                    "/tmp/oar-diag-should-fail.json",
                ]
            )
        self.assertEqual(rc, 2)
        self.assertIn("failed to write report", err)
        self.assertIn("path=", err)
        self.assertIn("error=OSError", err)
        self.assertIn("disk full", err)


class FinalizeMonotonicityMatrixTest(unittest.TestCase):
    """P1: evidence wins; explicit status cannot promote."""

    def test_matrix(self) -> None:
        cases = [
            # stages, coverage_incomplete, explicit, expected
            (("COMPLETED",), False, None, "COMPLETED"),
            (("COMPLETED",), False, "COMPLETED", "COMPLETED"),
            (("INCOMPLETE",), False, "COMPLETED", "INCOMPLETE"),
            ((), False, "COMPLETED", "INCOMPLETE"),
            (("COMPLETED",), True, "COMPLETED", "INCOMPLETE"),
            (("FAILED",), False, "INCOMPLETE", "FAILED"),
            (("STALE",), False, "INCOMPLETE", "STALE"),
            (("FAILED", "STALE"), False, "COMPLETED", "FAILED"),
            (("STALE", "INCOMPLETE"), False, None, "STALE"),
        ]
        for stages, cov_bad, explicit, expected in cases:
            with self.subTest(
                stages=stages, cov_bad=cov_bad, explicit=explicit, expected=expected
            ):
                session = DiagnosticSession(run_id="oar-matrix")
                session.set_coverage(
                    CoverageInfo(
                        mandatory_complete=not cov_bad,
                        omitted=("x",) if cov_bad else (),
                    )
                )
                for st in stages:
                    session.record_stage(
                        "s",
                        ExecutionStatus(st),
                        message=st.lower(),
                    )
                kw = {}
                if explicit is not None:
                    kw["status"] = ExecutionStatus(explicit)
                report = session.finalize(**kw)
                self.assertEqual(report.status.value, expected)
                # evidence_status alone matches when no explicit demotion beyond evidence
                ev = evidence_status(session.stages, session.coverage)
                if explicit is None:
                    self.assertEqual(report.status, ev)


if __name__ == "__main__":
    unittest.main()
