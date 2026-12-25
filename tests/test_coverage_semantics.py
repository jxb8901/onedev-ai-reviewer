"""Issue #75: coverage semantics, partial findings, diagnostics."""

import json
import unittest

from oar.diagnostics import ExecutionStatus
from oar.llm import MockLLMClient
from oar.publisher import render_markdown
from oar.result import ValidationError, parse_review_result
from oar.reviewer import (
    BasicStructuralValidator,
    ReviewEngine,
    ReviewError,
    ReviewInput,
    Verdict,
    _SYSTEM_PROMPT,
)

DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1 +1 @@\n"
    "-print(0)\n"
    "+print(1)\n"
)
FINDING = {
    "severity": "major",
    "path": "app.py",
    "line": 1,
    "message": "問題：合成缺陷\n\n建議：修正",
    "evidence": "print(1)",
}


def make_input():
    return ReviewInput(
        project="group/name",
        pr_number=7,
        title="Synthetic",
        description="",
        source_sha="a" * 40,
        target_sha="b" * 40,
        merge_base_sha="c" * 40,
        diff=DIFF,
        changed_paths=("app.py",),
        diff_complete=True,
        diff_byte_length=len(DIFF.encode()),
        diff_evidence_source="synthetic-test-evidence",
    )


def payload(**overrides):
    data = {
        "version": 1,
        "summary": "合成摘要",
        "coverage": "complete",
        "findings": [FINDING],
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


class CoverageSemanticsTests(unittest.TestCase):
    def test_prompt_semantics(self):
        self.assertIn("Missing external context alone", _SYSTEM_PROMPT)
        self.assertIn("coverage_limitations", _SYSTEM_PROMPT)
        self.assertIn("model_unable_to_review_all_supplied_diff", _SYSTEM_PROMPT)
        self.assertIn("verbatim contiguous whole lines", _SYSTEM_PROMPT)

    def test_complete_with_limitations_publishes_count_only(self):
        client = MockLLMClient(
            content=payload(coverage_limitations=["未提供呼叫端上下文"])
        )
        report = ReviewEngine(client).run(make_input(), model="mock")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(report.coverage_limitations, ("未提供呼叫端上下文",))
        text = report.render_result()
        self.assertIn("coverage_limitation: 未提供呼叫端上下文", text)
        self.assertIn("diff_bytes=", text)
        markdown = render_markdown(report)
        # Limitation text never published, but the summary must not
        # claim unqualified completeness: diff coverage is labelled
        # as such and a bounded limitation count is shown (#75).
        self.assertNotIn("未提供呼叫端上下文", markdown)
        self.assertIn(
            "**涵蓋範圍：** 完整（所提供差異）；另有 1 項涵蓋限制"
            "（完整上下文信心受限，詳情不公開）",
            markdown,
        )

    def test_complete_with_multiple_limitations_count(self):
        client = MockLLMClient(
            content=payload(
                coverage_limitations=["敏感限制甲", "敏感限制乙"]
            )
        )
        report = ReviewEngine(client).run(make_input(), model="mock")
        markdown = render_markdown(report)
        self.assertIn("另有 2 項涵蓋限制", markdown)
        self.assertNotIn("敏感限制甲", markdown)
        self.assertNotIn("敏感限制乙", markdown)

    def test_complete_without_limitations_no_note(self):
        client = MockLLMClient(content=payload())
        report = ReviewEngine(client).run(make_input(), model="mock")
        markdown = render_markdown(report)
        self.assertIn("**涵蓋範圍：** 完整（所提供差異）", markdown)
        self.assertNotIn("涵蓋限制", markdown)

    def test_incomplete_partial_findings_preserved_local_only(self):
        client = MockLLMClient(
            content=payload(
                coverage="incomplete",
                coverage_reason="model_unable_to_review_all_supplied_diff",
                coverage_limitations=["部分差異未能審閱"],
            )
        )
        report = ReviewEngine(client).run(
            make_input(), model="mock", publish=False
        )
        self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
        self.assertIs(report.verdict, Verdict.UNDETERMINED)
        self.assertFalse(report.published)
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(
            report.coverage_reason,
            "model_unable_to_review_all_supplied_diff",
        )
        text = report.render_result()
        self.assertIn("partial_findings: incomplete/unverified", text)
        self.assertIn("coverage_reason:", text)
        self.assertIn("coverage_reason=model_unable", report.render_diagnostics())
        with self.assertRaises(Exception):
            render_markdown(report)
        noncurrent = render_markdown(report, allow_noncurrent=True)
        self.assertIn("另有 1 項涵蓋限制", noncurrent)
        self.assertNotIn("部分差異未能審閱", noncurrent)

    def test_legacy_incomplete_reason_unspecified(self):
        client = MockLLMClient(content=payload(coverage="incomplete"))
        report = ReviewEngine(client).run(make_input(), model="mock")
        self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(report.coverage_reason, "unspecified")
        self.assertEqual(len(report.findings), 1)

    def test_garbage_coverage_is_schema_failed(self):
        client = MockLLMClient(content=payload(coverage="banana"))
        report = ReviewEngine(client).run(make_input(), model="mock")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(report.findings, ())

    def test_incomplete_invalid_finding_no_partial(self):
        bad = dict(FINDING, severity="bogus")
        client = MockLLMClient(
            content=payload(coverage="incomplete", findings=[bad])
        )
        report = ReviewEngine(client).run(make_input(), model="mock")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(report.findings, ())

    def test_reason_and_limitation_bounds(self):
        validator = BasicStructuralValidator()
        with self.assertRaises(ReviewError):
            validator.validate(
                payload(coverage_reason="output_length"), make_input()
            )
        with self.assertRaises(ReviewError):
            validator.validate(
                payload(coverage_limitations=["x"] * 9), make_input()
            )
        with self.assertRaises(ReviewError):
            validator.validate(
                payload(coverage_limitations=["x" * 201]), make_input()
            )

    def test_canonical_coverage_reason_limitations(self):
        base = {
            "schema_id": "oar.review_result.v1",
            "schema_version": 1,
            "execution_status": "INCOMPLETE",
            "verdict": "UNDETERMINED",
            "summary": "Synthetic.",
            "coverage": {
                "mandatory_complete": False,
                "truncated": False,
                "omitted": [],
                "reason": "output_length",
                "limitations": ["輸出被截斷"],
            },
            "findings": [],
        }
        parsed = parse_review_result(base)
        self.assertEqual(parsed.coverage.reason, "output_length")
        self.assertTrue(parsed.coverage.implies_incomplete())
        self.assertEqual(
            parsed.coverage.to_dict()["limitations"], ["輸出被截斷"]
        )
        completed = dict(base)
        completed["execution_status"] = "COMPLETED"
        completed["verdict"] = "NO_FINDINGS"
        completed["coverage"] = dict(
            base["coverage"], mandatory_complete=True
        )
        with self.assertRaises(ValidationError):
            parse_review_result(completed)
        legacy = dict(base)
        legacy["coverage"] = {
            "mandatory_complete": True,
            "truncated": False,
            "omitted": [],
        }
        legacy["execution_status"] = "COMPLETED"
        legacy["verdict"] = "NO_FINDINGS"
        parsed = parse_review_result(legacy)
        self.assertNotIn("reason", parsed.coverage.to_dict())


if __name__ == "__main__":
    unittest.main()
