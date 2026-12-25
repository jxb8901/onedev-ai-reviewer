"""Synthetic tests for structured review result validation (OAR-08).

Offline only: no OneDev, no gateway, no real review content beyond
synthetic fixture strings.
"""


import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from oar.cli import main
from oar.diagnostics import ExecutionStatus
from oar.result import (
    FIXTURE_NAMES,
    SCHEMA_ID,
    SCHEMA_VERSION,
    MAX_RESULT_BYTES,
    Severity,
    ValidationError,
    Verdict,
    build_fixture_payload,
    expected_verdict,
    parse_review_result,
    parse_review_result_json,
    validate_fixture,
    validate_repo_relative_path,
)


def _valid_completed(**overrides):
    payload = build_fixture_payload("empty-completed")
    assert isinstance(payload, dict)
    payload = copy.deepcopy(payload)
    payload.update(overrides)
    return payload


class SchemaAndParseTest(unittest.TestCase):
    def test_empty_completed_is_valid_no_findings(self) -> None:
        result = parse_review_result(build_fixture_payload("empty-completed"))
        self.assertIs(result.execution_status, ExecutionStatus.COMPLETED)
        self.assertIs(result.verdict, Verdict.NO_FINDINGS)
        self.assertEqual(result.findings, ())
        self.assertTrue(result.is_empty_completed())

    def test_incomplete_is_not_empty_completed(self) -> None:
        result = parse_review_result(build_fixture_payload("incomplete"))
        self.assertIs(result.execution_status, ExecutionStatus.INCOMPLETE)
        self.assertIs(result.verdict, Verdict.UNDETERMINED)
        self.assertFalse(result.is_empty_completed())
        self.assertEqual(result.findings, ())

    def test_failed_undetermined(self) -> None:
        result = parse_review_result(build_fixture_payload("failed"))
        self.assertIs(result.execution_status, ExecutionStatus.FAILED)
        self.assertIs(result.verdict, Verdict.UNDETERMINED)

    def test_changes_suggested_and_required(self) -> None:
        suggested = parse_review_result(build_fixture_payload("changes-suggested"))
        self.assertIs(suggested.verdict, Verdict.CHANGES_SUGGESTED)
        self.assertEqual(len(suggested.findings), 1)
        self.assertEqual(len(suggested.knowledge_suggestions), 1)

        required = parse_review_result(build_fixture_payload("changes-required"))
        self.assertIs(required.verdict, Verdict.CHANGES_REQUIRED)
        self.assertIs(required.findings[0].severity, Severity.REQUIRED)

    def test_round_trip_json(self) -> None:
        original = parse_review_result(build_fixture_payload("changes-suggested"))
        again = parse_review_result_json(original.to_json())
        self.assertEqual(again.to_dict(), original.to_dict())

    def test_schema_id_and_version_required_semantics(self) -> None:
        payload = _valid_completed(schema_id="other.v1")
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(payload)
        self.assertIn("schema_id", str(ctx.exception))
        self.assertNotIn("other.v1", ctx.exception.public_message())

        payload = _valid_completed(schema_version=2)
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(payload)
        self.assertIn("schema_version", str(ctx.exception))

        payload = _valid_completed()
        del payload["schema_id"]
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

        payload = _valid_completed()
        del payload["schema_version"]
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_unknown_top_level_key_rejected_without_echo(self) -> None:
        payload = _valid_completed()
        payload["merge_approved"] = True
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(payload)
        public = ctx.exception.public_message()
        self.assertIn("unknown keys", public)
        self.assertNotIn("merge_approved", public)


class RejectionTest(unittest.TestCase):
    def test_malformed_json_rejected(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json("{not json")
        self.assertEqual(
            ctx.exception.public_message(),
            "$: malformed or truncated JSON",
        )

    def test_truncated_json_rejected_not_no_findings(self) -> None:
        raw = build_fixture_payload("truncated-json")
        assert isinstance(raw, str)
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json(raw)
        self.assertIn("malformed or truncated JSON", str(ctx.exception))

    def test_duplicate_json_keys_rejected(self) -> None:
        # Second execution_status would otherwise overwrite FAILED → COMPLETED.
        raw = (
            '{"schema_id":"oar.review_result.v1","schema_version":1,'
            '"execution_status":"FAILED","execution_status":"COMPLETED",'
            '"verdict":"NO_FINDINGS","summary":"x",'
            '"coverage":{"mandatory_complete":true,"truncated":false},'
            '"findings":[]}'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json(raw)
        self.assertIn("duplicate key", ctx.exception.public_message())

    def test_nested_duplicate_keys_rejected(self) -> None:
        raw = (
            '{"schema_id":"oar.review_result.v1","schema_version":1,'
            '"execution_status":"COMPLETED","verdict":"NO_FINDINGS",'
            '"summary":"x",'
            '"coverage":{"mandatory_complete":true,"truncated":false,'
            '"truncated":true},"findings":[]}'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json(raw)
        self.assertIn("duplicate key", ctx.exception.public_message())

    def test_nonstandard_json_constant_rejected(self) -> None:
        raw = (
            '{"schema_id":"oar.review_result.v1","schema_version":1,'
            '"execution_status":"COMPLETED","verdict":"NO_FINDINGS",'
            '"summary":"x",'
            '"coverage":{"mandatory_complete":true,"truncated":false},'
            '"findings":[],"knowledge_suggestions":[{"id":"KS1","action":"add",'
            '"target":"new-skill","related_findings":[],"title":"t",'
            '"proposed_content":NaN,"rationale":"r"}]}'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json(raw)
        self.assertIn("nonstandard JSON constant", ctx.exception.public_message())

    def test_truncated_coverage_always_rejected(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(build_fixture_payload("truncated-coverage"))
        self.assertIn("truncated", str(ctx.exception).lower())

    def test_invalid_severity_rejected_without_echo(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(build_fixture_payload("invalid-severity"))
        public = ctx.exception.public_message()
        self.assertIn("severity", public)
        self.assertNotIn("critical", public)

    def test_invalid_path_traversal_rejected(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(build_fixture_payload("invalid-path"))
        self.assertIn("traversal", str(ctx.exception))

    def test_absolute_path_rejected(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["findings"][0]["path"] = "/etc/passwd"
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_invalid_line_rejected(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["findings"][0]["start_line"] = 0
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["findings"][0]["start_line"] = 10
        payload["findings"][0]["end_line"] = 5
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        del payload["findings"][0]["start_line"]
        payload["findings"][0]["end_line"] = 3
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_bool_line_rejected(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["findings"][0]["start_line"] = True
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_empty_evidence_or_summary_rejected(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["findings"][0]["evidence"] = "   "
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_oversize_payload_rejected(self) -> None:
        huge = "{" + ("x" * (MAX_RESULT_BYTES + 10))
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result_json(huge)
        self.assertIn("exceeds", str(ctx.exception))

    def test_completed_without_mandatory_coverage_rejected(self) -> None:
        payload = _valid_completed()
        payload["coverage"]["mandatory_complete"] = False
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_verdict_mismatch_rejected(self) -> None:
        payload = _valid_completed(verdict=Verdict.CHANGES_REQUIRED.value)
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(payload)
        self.assertIn("verdict", str(ctx.exception))

    def test_incomplete_cannot_claim_no_findings(self) -> None:
        payload = build_fixture_payload("incomplete")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["verdict"] = Verdict.NO_FINDINGS.value
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_duplicate_finding_ids_rejected(self) -> None:
        payload = build_fixture_payload("changes-required")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        f = copy.deepcopy(payload["findings"][0])
        payload["findings"] = [f, copy.deepcopy(f)]
        # Two required findings → still CHANGES_REQUIRED, but duplicate id.
        with self.assertRaises(ValidationError) as ctx:
            parse_review_result(payload)
        self.assertIn("duplicate", str(ctx.exception))

    def test_related_finding_must_exist(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["knowledge_suggestions"][0]["related_findings"] = ["missing"]
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_knowledge_remove_rejects_proposed_content(self) -> None:
        payload = _valid_completed()
        payload["knowledge_suggestions"] = [
            {
                "id": "KS-RM",
                "action": "remove",
                "target": "python-style",
                "related_findings": [],
                "title": "移除過時規則",
                "proposed_content": "should be empty",
                "rationale": "不再適用。",
            }
        ]
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_knowledge_path_target_rejected(self) -> None:
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = copy.deepcopy(payload)
        payload["knowledge_suggestions"][0]["target"] = "knowledge/style.md"
        with self.assertRaises(ValidationError):
            parse_review_result(payload)

    def test_integer_bool_coverage_flags_rejected(self) -> None:
        payload = _valid_completed()
        payload["coverage"]["mandatory_complete"] = 1
        with self.assertRaises(ValidationError):
            parse_review_result(payload)


class PathHelperTest(unittest.TestCase):
    def test_valid_relative(self) -> None:
        self.assertEqual(
            validate_repo_relative_path("src/oar/result.py"),
            "src/oar/result.py",
        )

    def test_rejects_traversal_and_absolute(self) -> None:
        for bad in ("../x", "/abs", "a/./b", "a//b", "C:\\windows"):
            with self.assertRaises(ValidationError):
                validate_repo_relative_path(bad)


class ExpectedVerdictTest(unittest.TestCase):
    def test_tables(self) -> None:
        from oar.result import Coverage, Finding

        cov_ok = Coverage(mandatory_complete=True, truncated=False)
        cov_bad = Coverage(mandatory_complete=False, truncated=False)
        suggestion = Finding(
            severity=Severity.SUGGESTION,
            summary="s",
            evidence="e",
            path="a.py",
        )
        required = Finding(
            severity=Severity.REQUIRED,
            summary="s",
            evidence="e",
            path="a.py",
        )
        self.assertIs(
            expected_verdict(ExecutionStatus.COMPLETED, (), cov_ok),
            Verdict.NO_FINDINGS,
        )
        self.assertIs(
            expected_verdict(ExecutionStatus.COMPLETED, (suggestion,), cov_ok),
            Verdict.CHANGES_SUGGESTED,
        )
        self.assertIs(
            expected_verdict(ExecutionStatus.COMPLETED, (required,), cov_ok),
            Verdict.CHANGES_REQUIRED,
        )
        self.assertIs(
            expected_verdict(ExecutionStatus.INCOMPLETE, (), cov_bad),
            Verdict.UNDETERMINED,
        )


class FixtureCatalogTest(unittest.TestCase):
    def test_all_fixtures_have_expected_validity(self) -> None:
        expect_ok = {
            "empty-completed",
            "changes-suggested",
            "changes-required",
            "incomplete",
            "failed",
        }
        expect_fail = {
            "invalid-severity",
            "invalid-path",
            "truncated-json",
            "truncated-coverage",
        }
        self.assertEqual(set(FIXTURE_NAMES), expect_ok | expect_fail)
        for name in expect_ok:
            ok, message = validate_fixture(name)
            self.assertTrue(ok, msg=f"{name}: {message}")
        for name in expect_fail:
            ok, message = validate_fixture(name)
            self.assertFalse(ok, msg=f"{name} should fail: {message}")


class CliValidateResultTest(unittest.TestCase):
    def test_fixture_empty_completed_exits_zero(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(["validate-result", "--fixture", "empty-completed"])
        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("verdict=NO_FINDINGS", out)
        self.assertIn("empty_completed=True", out)

    def test_fixture_incomplete_valid_document(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(["validate-result", "--fixture", "incomplete"])
        self.assertEqual(code, 0)
        self.assertIn("verdict=UNDETERMINED", stdout.getvalue())
        self.assertIn("empty_completed=False", stdout.getvalue())

    def test_fixture_invalid_exits_one(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(["validate-result", "--fixture", "truncated-json"])
        self.assertEqual(code, 1)
        self.assertIn("validate-result failed", stderr.getvalue())

    def test_input_file_round_trip(self) -> None:
        payload = build_fixture_payload("changes-required")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            out = Path(tmp) / "out.json"
            src.write_text(json.dumps(payload), encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(
                    [
                        "validate-result",
                        "--input",
                        str(src),
                        "--output",
                        str(out),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertTrue(out.is_file())
            again = parse_review_result_json(out.read_text(encoding="utf-8"))
            self.assertIs(again.verdict, Verdict.CHANGES_REQUIRED)

    def test_help_lists_command(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main([])
        self.assertEqual(code, 0)
        self.assertIn("validate-result", stdout.getvalue())


class ArchitectureSeparationTest(unittest.TestCase):
    def test_verdicts_are_not_execution_statuses(self) -> None:
        statuses = {s.value for s in ExecutionStatus}
        verdicts = {v.value for v in Verdict}
        self.assertFalse(statuses & verdicts)
        self.assertEqual(
            verdicts,
            {
                "NO_FINDINGS",
                "CHANGES_SUGGESTED",
                "CHANGES_REQUIRED",
                "UNDETERMINED",
            },
        )
        self.assertEqual(SCHEMA_ID, "oar.review_result.v1")
        self.assertEqual(SCHEMA_VERSION, 1)


class SafeErrorContractTest(unittest.TestCase):
    def test_trusted_detail_redacts_secrets(self) -> None:
        err = ValidationError(
            "invalid severity",
            path="findings[0].severity",
            trusted_detail="token=synth-secret-value",
        )
        public = err.public_message()
        self.assertEqual(public, "findings[0].severity: invalid severity")
        self.assertNotIn("synth-secret-value", public)
        trusted = err.trusted_message(secrets_list=["synth-secret-value"])
        self.assertNotIn("synth-secret-value", trusted)
        self.assertIn("detail=", trusted)


if __name__ == "__main__":
    unittest.main()
