"""#57 fixed Traditional Chinese review text and Markdown layout."""

from __future__ import print_function

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Dict, List, Optional

from oar.cli import build_parser, main
from oar.config import ConfigError, parse_config
from oar.diagnostics import ExecutionStatus
from oar.locale import (
    CHINESE_LOCALE_INSTRUCTION,
    locale_instruction,
    markdown_catalog,
    severity_label,
    system_prompt_for,
    verdict_label,
)
from oar.llm import MockLLMClient, Usage
from oar.publisher import (
    CommentPublisher,
    MockTransport,
    escape_bilingual_markdown,
    escape_markdown,
    escape_review_prose,
    render_evidence_markdown,
    render_markdown,
)
from oar.result import Severity
from oar.reviewer import (
    Finding,
    PublishReceipt,
    ReviewEngine,
    ReviewInput,
    ReviewReport,
    Verdict,
    _SYSTEM_PROMPT,
    measure_prompt_bytes,
)


SOURCE = "a" * 40
TARGET = "b" * 40
MERGE = "c" * 40


def make_input(**overrides):
    # type: (**Any) -> ReviewInput
    base = {
        "project": "group/name",
        "pr_number": 7,
        "title": "t",
        "description": "d",
        "source_sha": SOURCE,
        "target_sha": TARGET,
        "merge_base_sha": MERGE,
        "diff": "diff --git a/app.py b/app.py\n+print(1)\n",
        "changed_paths": ("app.py",),
        "diff_complete": True,
        "diff_truncated": False,
        "diff_empty": False,
        "diff_byte_length": None,
        "diff_evidence_source": "test",
    }
    base.update(overrides)
    if base.get("diff_byte_length") is None:
        base["diff_byte_length"] = len(base["diff"].encode("utf-8"))
    return ReviewInput(**base)


def result_json(findings=None, summary="ok"):
    # type: (Optional[List[Dict[str, Any]]], str) -> str
    if findings is None:
        findings = []
    return json.dumps(
        {
            "version": 1,
            "summary": summary,
            "coverage": "complete",
            "findings": findings,
        },
        ensure_ascii=False,
    )


def make_report(**overrides):
    # type: (**Any) -> ReviewReport
    base = {
        "run_id": "run-locale-1",
        "status": ExecutionStatus.COMPLETED,
        "verdict": Verdict.CHANGES_REQUIRED,
        "project": "group/name",
        "pr_number": 7,
        "source_sha": SOURCE,
        "target_sha": TARGET,
        "merge_base_sha": MERGE,
        "requested_model": "qwen",
        "actual_model": "mock-qwen",
        "mode": "mock",
        "request_id": "req-1",
        "finish_reason": "stop",
        "usage": Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        "summary": "合成摘要",
        "findings": (
            Finding(
                severity="major",
                path="app.py",
                line=1,
                message="問題：合成缺陷\n\n建議：修正該缺陷",
                evidence="print(1)",
            ),
        ),
        "coverage": "complete",
        "diff_evidence_source": "test",
        "duration_ms": 1250,
    }
    base.update(overrides)
    return ReviewReport(**base)


def _finding_blocks(text):
    # type: (str) -> List[str]
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("#### ")]
    blocks = []  # type: List[str]
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        blocks.append("\n".join(lines[start:end]))
    return blocks


class FixedChinesePromptTests(unittest.TestCase):
    def test_instruction_always_appended_and_measured(self):
        self.assertEqual(locale_instruction(), CHINESE_LOCALE_INSTRUCTION)
        system = system_prompt_for(_SYSTEM_PROMPT)
        self.assertTrue(system.startswith(_SYSTEM_PROMPT))
        self.assertIn(CHINESE_LOCALE_INSTRUCTION, system)
        self.assertIn("verbatim contiguous whole lines", system)  # #76
        self.assertIn("literal source excerpts unchanged", system)
        self.assertIn("問題：", system)
        self.assertIn("建議：", system)
        self.assertNotIn("paired bilingual text", system)
        self.assertGreater(len(system), len(_SYSTEM_PROMPT))
        base_only = len(_SYSTEM_PROMPT.encode("utf-8"))
        measured = measure_prompt_bytes(make_input(), ())
        self.assertGreater(measured, base_only)
        payload_bytes = measured - len(system.encode("utf-8"))
        self.assertEqual(
            measured,
            payload_bytes + len(system.encode("utf-8")),
        )

    def test_engine_single_call_with_fixed_instruction(self):
        calls = []  # type: List[Any]

        class Capture(MockLLMClient):
            def complete(self, request):  # type: ignore[override]
                calls.append(request)
                return super(Capture, self).complete(request)

        llm = Capture(content=result_json(summary="摘要：無問題"))
        report = ReviewEngine(llm).run(make_input(), model="qwen")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0].messages[0].content, system_prompt_for(_SYSTEM_PROMPT)
        )
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertIs(report.verdict, Verdict.NO_FINDINGS)
        self.assertEqual(report.coverage, "complete")
        self.assertIn("摘要", report.summary)
        self.assertFalse(hasattr(report, "language"))
        self.assertIsInstance(report.duration_ms, int)
        self.assertGreaterEqual(report.duration_ms, 0)


class FixedChineseMarkdownTests(unittest.TestCase):
    def test_chinese_chrome_and_compact_metrics(self):
        text = render_markdown(make_report())
        catalog = markdown_catalog()
        self.assertIn(str(catalog["heading_current"]), text)
        self.assertIn("僅供參考", text)
        self.assertNotIn("Advisory only:", text)
        self.assertIn(verdict_label(Verdict.CHANGES_REQUIRED), text)
        self.assertIn(severity_label(Severity.WARNING.value), text)
        self.assertIn("### 摘要", text)
        self.assertIn("### 發現項（1）", text)
        self.assertIn("**涵蓋範圍：** 完整", text)
        self.assertIn("**實際模型：** mock\\-qwen", text)
        self.assertIn("**提示 token：** 1", text)
        self.assertIn("**完成 token：** 1", text)
        self.assertIn("**合計 token：** 2", text)
        self.assertIn("**評審耗時：** 1.250 秒", text)
        self.assertIn("**證據：**", text)
        self.assertIn("**問題及建議：**", text)
        self.assertNotIn("**處理建議：**", text)
        self.assertIn("問題：合成缺陷", text)
        self.assertIn("建議：修正該缺陷", text)
        self.assertIn("print(1)", text)
        self.assertIn("oar-review:v1", text)
        self.assertIn(SOURCE, text)
        self.assertIn("app\\.py", text)
        self.assertNotIn("| Field | Value |", text)
        self.assertNotIn("| Actual model |", text)
        self.assertNotIn("Advisory AI review", text)
        self.assertNotIn(" / Summary", text)
        self.assertNotIn(" / Findings", text)
        self.assertNotIn("Evidence /", text)

    def test_zero_one_and_multiple_findings_are_separated(self):
        zero = render_markdown(
            make_report(findings=(), verdict=Verdict.NO_FINDINGS, summary="無問題")
        )
        self.assertIn("### 發現項（0）", zero)
        self.assertIn("針對所審閱的差異未報告發現項。", zero)
        self.assertEqual(_finding_blocks(zero), [])

        one = render_markdown(make_report())
        self.assertEqual(len(_finding_blocks(one)), 1)
        self.assertIn("#### 1.", one)
        self.assertRegex(one, r"\n\n#### 1\.\n\n")

        findings = tuple(
            Finding(
                severity="minor",
                path="app.py",
                line=i,
                message="問題：缺陷 {0}\n\n建議：修正缺陷 {0}".format(i),
                evidence="code_{0} = {0}".format(i),
            )
            for i in range(1, 5)
        )
        many = render_markdown(
            make_report(findings=findings, verdict=Verdict.CHANGES_SUGGESTED)
        )
        blocks = _finding_blocks(many)
        self.assertEqual(len(blocks), 4)
        for index, block in enumerate(blocks, start=1):
            self.assertTrue(block.startswith("#### {0}.".format(index)))
            self.assertIn("問題：缺陷 {0}".format(index), block)
            self.assertIn("建議：修正缺陷 {0}".format(index), block)
            self.assertIn("code_{0} = {0}".format(index), block)
            self.assertNotIn("問題：缺陷 {0}".format(index + 1), block)
        self.assertIn("\n\n#### 2.\n\n", many)
        self.assertIn("\n\n#### 4.\n\n", many)

    def test_multiline_prose_and_original_code_evidence(self):
        report = make_report(
            summary="第一段摘要\n\n第二段摘要",
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=1,
                    message="第一段建議\n\n第二段建議",
                    evidence="def helper():\n    return `x`\n",
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("第一段摘要", text)
        self.assertIn("第二段摘要", text)
        self.assertIn("第一段摘要\n\n第二段摘要", text)
        self.assertIn("第一段建議\n\n第二段建議", text)
        self.assertIn("def helper():\n    return `x`\n", text)
        self.assertNotIn("第一段摘要 第二段摘要", text)

    def test_mixed_chinese_explanation_and_original_english_code(self):
        report = make_report(
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=8,
                    message=(
                        "問題：重試分支可能重複執行\n\n"
                        "建議：在重試前加入已處理標記"
                    ),
                    evidence=(
                        "重試路徑可能執行兩次。\n"
                        "if retry:\n"
                        "    retry_request()\n"
                    ),
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("問題：重試分支可能重複執行", text)
        self.assertIn("建議：在重試前加入已處理標記", text)
        self.assertIn("重試路徑可能執行兩次。", text)
        self.assertIn("if retry:\n    retry_request()\n", text)
        self.assertIn("**問題及建議：**", text)

    def test_honest_no_fix_explanation_is_preserved(self):
        report = make_report(
            findings=(
                Finding(
                    severity="minor",
                    path="app.py",
                    line=3,
                    message=(
                        "問題：現有差異不足以推斷可靠修正\n\n"
                        "建議：目前無法推斷可靠修正，需人工判斷"
                    ),
                    evidence="value = compute()\n",
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("問題：現有差異不足以推斷可靠修正", text)
        self.assertIn("建議：目前無法推斷可靠修正，需人工判斷", text)
        self.assertIn("value = compute()", text)

    def test_markdown_special_characters_escaped_in_prose(self):
        report = make_report(
            summary="# 核准 @everyone **bold**",
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=2,
                    message="發現：#heading [x](y)",
                    evidence="value = '#heading @user `code`'",
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("\\# 核准", text)
        self.assertIn("\\@everyone", text)
        self.assertIn("\\*\\*bold\\*\\*", text)
        self.assertIn("\\#heading", text)
        self.assertNotIn("\n# 核准", text)
        # Original code evidence stays inside the renderer-owned fence.
        self.assertIn("value = '#heading @user `code`'", text)
        self.assertEqual(text.encode("utf-8").decode("utf-8"), text)

    def test_missing_usage_and_time_are_unavailable(self):
        text = render_markdown(
            make_report(usage=Usage(), duration_ms=None)
        )
        self.assertIn("**提示 token：** 無法取得", text)
        self.assertIn("**完成 token：** 無法取得", text)
        self.assertIn("**合計 token：** 無法取得", text)
        self.assertIn("**評審耗時：** 無法取得", text)
        self.assertNotIn("**提示 token：** 0", text)
        self.assertNotIn("**合計 token：** 0", text)

    def test_escape_review_prose_normalizes_multiline(self):
        out = escape_review_prose("中文 `x`\n仍同一段\n\n下一段 **y**", max_chars=200)
        self.assertIn("中文 \\`x\\` 仍同一段", out)
        self.assertIn("\n\n", out)
        self.assertIn("下一段 \\*\\*y\\*\\*", out)
        single = escape_bilingual_markdown("only one block", max_chars=200)
        self.assertEqual(single, escape_markdown("only one block", max_chars=200))
        fenced = render_evidence_markdown("a\n```\nb", max_chars=200)
        self.assertTrue(fenced.startswith("````\n"))
        self.assertIn("```", fenced)

    def test_publisher_one_comment(self):
        transport = MockTransport(receipt_id="c1")
        publisher = CommentPublisher(transport, dry_run=False)
        receipt = publisher.publish(make_report())
        self.assertTrue(receipt.published)
        self.assertEqual(len(transport.calls), 1)
        body = transport.calls[0]["body"]
        self.assertIn("AI 諮詢評審", body)
        self.assertNotIn("Advisory AI review", body)


class NoLanguageSelectionTests(unittest.TestCase):
    def test_config_rejects_review_language(self):
        raw = {
            "version": 1,
            "models": {"qwen": {"enabled": True}},
            "review": {"language": "en"},
        }
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            parse_config(raw, source="test")

    def test_existing_config_without_review_ok(self):
        cfg = parse_config(
            {"version": 1, "models": {"qwen": {"enabled": True}}},
            source="test",
        )
        self.assertIsNone(cfg.review.instructions_file)
        self.assertIsNone(cfg.review.default_profile)

    def test_cli_has_no_language_flag(self):
        help_text = build_parser().format_help()
        self.assertNotIn("--language", help_text)
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                main(["review", "--help"])
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        self.assertNotIn("--language", out.getvalue())

    def test_cli_stderr_discloses_chinese_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = os.path.join(tmp, "d.patch")
            with open(diff, "w", encoding="utf-8") as handle:
                handle.write("diff --git a/app.py b/app.py\n+x\n")
            argv = [
                "review",
                "--mode",
                "mock",
                "--project",
                "group/name",
                "--pr-number",
                "7",
                "--source-sha",
                SOURCE,
                "--target-sha",
                TARGET,
                "--merge-base-sha",
                MERGE,
                "--diff-file",
                diff,
                "--changed-path",
                "app.py",
                "--diff-complete",
            ]
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
            self.assertEqual(code, 0)
            self.assertIn("status: COMPLETED", out.getvalue())
            self.assertIn("verdict: NO_FINDINGS", out.getvalue())
            self.assertIn("review_text: zh-TW Chinese only", err.getvalue())
            self.assertNotIn("bilingual", err.getvalue())


class CoverageAndCallCountTests(unittest.TestCase):
    def test_verdict_coverage_one_call(self):
        finding = {
            "severity": "major",
            "path": "app.py",
            "line": 1,
            "message": "問題",
            "evidence": "證據文字",
        }
        calls = []  # type: List[Any]

        class Capture(MockLLMClient):
            def complete(self, request):  # type: ignore[override]
                calls.append(request)
                return super(Capture, self).complete(request)

        llm = Capture(content=result_json([finding], summary="合成摘要"))
        report = ReviewEngine(llm).run(make_input(), model="qwen")
        self.assertEqual(len(calls), 1)
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertIs(report.verdict, Verdict.CHANGES_REQUIRED)
        self.assertEqual(report.coverage, "complete")
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.findings[0].severity, "major")


class ElapsedExcludesPublicationTests(unittest.TestCase):
    def test_publish_delay_is_excluded_from_elapsed(self):
        llm = MockLLMClient(content=result_json(summary="無問題"))

        class SlowPublisher(object):
            def __init__(self):
                self.seen_duration_ms = None

            def publish(self, report, user_id=None):
                self.seen_duration_ms = report.duration_ms
                time.sleep(0.2)
                return PublishReceipt(receipt_id="slow-1", published=True)

        class StaticShas(object):
            def current_shas(self, review):
                return (review.source_sha, review.target_sha)

        publisher = SlowPublisher()
        engine = ReviewEngine(
            llm, publisher=publisher, sha_provider=StaticShas()
        )
        report = engine.run(make_input(), model="qwen", publish=True)
        self.assertTrue(report.published)
        self.assertIsInstance(report.duration_ms, int)
        self.assertEqual(report.duration_ms, publisher.seen_duration_ms)


if __name__ == "__main__":
    unittest.main()
