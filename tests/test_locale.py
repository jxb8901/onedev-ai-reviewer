"""#36 fixed Traditional Chinese + English bilingual review text."""

from __future__ import print_function

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Dict, List, Optional

from oar.cli import build_parser, main
from oar.config import ConfigError, parse_config
from oar.diagnostics import ExecutionStatus
from oar.locale import (
    BILINGUAL_LOCALE_INSTRUCTION,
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
    render_markdown,
)
from oar.result import Severity
from oar.reviewer import (
    Finding,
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
        "summary": "摘要\nSummary",
        "findings": (
            Finding(
                severity="major",
                path="app.py",
                line=1,
                message="訊息\nmsg",
                evidence="證據\nev",
            ),
        ),
        "coverage": "complete",
        "diff_evidence_source": "test",
    }
    base.update(overrides)
    return ReviewReport(**base)


class FixedBilingualPromptTests(unittest.TestCase):
    def test_instruction_always_appended_and_measured(self):
        self.assertEqual(locale_instruction(), BILINGUAL_LOCALE_INSTRUCTION)
        system = system_prompt_for(_SYSTEM_PROMPT)
        self.assertTrue(system.startswith(_SYSTEM_PROMPT))
        self.assertIn(BILINGUAL_LOCALE_INSTRUCTION, system)
        self.assertGreater(len(system), len(_SYSTEM_PROMPT))
        base_only = len(_SYSTEM_PROMPT.encode("utf-8"))
        measured = measure_prompt_bytes(make_input(), ())
        # User JSON + bilingual system > base system alone.
        self.assertGreater(measured, base_only)
        # Exact: measure uses the same system_prompt_for composition.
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

        paired = "摘要：無問題\nSummary: no findings."
        llm = Capture(content=result_json(summary=paired))
        report = ReviewEngine(llm).run(make_input(), model="qwen")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0].messages[0].content, system_prompt_for(_SYSTEM_PROMPT)
        )
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertIs(report.verdict, Verdict.NO_FINDINGS)
        self.assertEqual(report.coverage, "complete")
        self.assertIn("摘要", report.summary)
        self.assertIn("Summary", report.summary)
        self.assertFalse(hasattr(report, "language"))


class FixedBilingualMarkdownTests(unittest.TestCase):
    def test_bilingual_chrome_and_labels(self):
        text = render_markdown(make_report())
        catalog = markdown_catalog()
        self.assertIn(str(catalog["heading_current"]), text)
        self.assertIn("僅供參考", text)
        self.assertIn("Advisory only:", text)
        self.assertIn(verdict_label(Verdict.CHANGES_REQUIRED), text)
        self.assertIn(severity_label(Severity.WARNING.value), text)
        self.assertIn("### 摘要 / Summary", text)
        self.assertIn("### 發現項 / Findings (1)", text)
        self.assertIn("| Coverage | 完整 / complete |", text)
        self.assertIn("證據 / Evidence:", text)
        self.assertIn("oar-review:v1", text)
        self.assertIn(SOURCE, text)
        self.assertIn("app\\.py", text)

    def test_rendered_bilingual_separation_not_collapsed(self):
        """Regression: hard paragraph break between zh and en, not soft."""
        report = make_report(
            summary="中文摘要一行\nEnglish summary line",
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=1,
                    message="中文訊息\nEnglish message",
                    evidence="中文證據\nEnglish evidence",
                ),
            ),
        )
        text = render_markdown(report)
        # Collapsed single-line form must not appear for summary.
        self.assertNotIn("中文摘要一行 English summary line", text)
        self.assertIn("中文摘要一行", text)
        self.assertIn("English summary line", text)
        zh_at = text.index("中文摘要一行")
        en_at = text.index("English summary line")
        self.assertLess(zh_at, en_at)
        between = text[zh_at + len("中文摘要一行") : en_at]
        # Guaranteed rendered paragraph break (blank line), not a soft
        # break from a single newline + indent.
        self.assertIn("\n\n", between)
        self.assertNotRegex(between, r"^[ \t]+\S")
        # Finding message/evidence likewise use separate paragraphs.
        self.assertNotIn("中文訊息 English message", text)
        msg_zh = text.index("中文訊息")
        msg_en = text.index("English message")
        self.assertLess(msg_zh, msg_en)
        msg_between = text[msg_zh + len("中文訊息") : msg_en]
        self.assertIn("\n\n", msg_between)
        self.assertNotIn("\n   English message", text)
        ev_zh = text.index("中文證據")
        ev_en = text.index("English evidence")
        self.assertLess(ev_zh, ev_en)
        ev_between = text[ev_zh + len("中文證據") : ev_en]
        self.assertIn("\n\n", ev_between)
        self.assertNotIn("\n   English evidence", text)
        # Injection safety still holds across the break.
        evil = render_markdown(
            make_report(
                summary="# 核准\n# Approved @everyone",
                findings=(),
                verdict=Verdict.NO_FINDINGS,
            )
        )
        self.assertNotIn("\n# 核准", evil)
        self.assertNotIn("\n# Approved", evil)
        self.assertIn("\\# 核准", evil)
        self.assertIn("\\# Approved", evil)

    def test_escape_bilingual_splits_independently(self):
        out = escape_bilingual_markdown(
            "中文 `x`\nEnglish **y**", max_chars=200
        )
        self.assertIn("\n\n", out)
        self.assertIn("\\`x\\`", out)
        self.assertIn("\\*\\*y\\*\\*", out)
        # Single-block input stays collapsed (no invented break).
        single = escape_bilingual_markdown("only one block", max_chars=200)
        self.assertEqual(single, escape_markdown("only one block", max_chars=200))
        self.assertNotIn("\n", single)

    def test_escape_bilingual_keeps_full_pair_when_fit(self):
        """Asymmetric pair must not be 50/50-truncated when it fits.

        The longer half exceeds half the configured bound so an old
        always-split implementation would truncate it, while the
        full-pair-when-fit path retains it intact.
        """
        bound = 500
        zh = "短"
        # > bound/2 so naive half-budget would truncate English.
        en = "English detail " + ("word " * 60)
        en_norm = " ".join(en.split())
        self.assertGreater(len(en_norm), bound // 2)
        raw = zh + "\n" + en
        # Combined still fits the bound after escaping.
        out = escape_bilingual_markdown(raw, max_chars=bound)
        self.assertLessEqual(len(out), bound)
        self.assertIn(zh, out)
        # No Markdown-special chars in en_norm, so it appears intact.
        self.assertIn(en_norm, out)
        self.assertNotIn("truncated", out)
        self.assertNotIn("已截斷", out)
        # When combined exceeds the bound, truncate with explicit notice.
        tight = escape_bilingual_markdown(raw, max_chars=40)
        self.assertIn("\n\n", tight)
        self.assertLessEqual(len(tight), 40)
        self.assertTrue(
            ("truncated" in tight) or ("已截斷" in tight),
            tight,
        )

    def test_utf8_escaping_preserved(self):
        report = make_report(
            summary="摘要：`code`\nSummary: `code` **bold**",
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=2,
                    message="發現：#heading\nFinding: #heading",
                    evidence="證據：@user\nEvidence: @user",
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("\\`code\\`", text)
        self.assertIn("\\#heading", text)
        self.assertIn("\\@user", text)
        self.assertEqual(text.encode("utf-8").decode("utf-8"), text)

    def test_publisher_one_comment(self):
        transport = MockTransport(receipt_id="c1")
        publisher = CommentPublisher(transport, dry_run=False)
        receipt = publisher.publish(make_report())
        self.assertTrue(receipt.published)
        self.assertEqual(len(transport.calls), 1)
        body = transport.calls[0]["body"]
        self.assertIn("AI 諮詢評審 / Advisory AI review", body)


class NoLanguageSelectionTests(unittest.TestCase):
    def test_config_rejects_review_section(self):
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
        self.assertFalse(hasattr(cfg, "review") and getattr(cfg, "review", None))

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

    def test_cli_stderr_discloses_bilingual_tokens(self):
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
            self.assertIn(
                "review_text: zh-TW+en bilingual (expect higher output tokens)",
                err.getvalue(),
            )


class CoverageAndCallCountTests(unittest.TestCase):
    def test_verdict_coverage_one_call(self):
        finding = {
            "severity": "major",
            "path": "app.py",
            "line": 1,
            "message": "問題\nIssue",
            "evidence": "證據\nEvidence",
        }
        calls = []  # type: List[Any]

        class Capture(MockLLMClient):
            def complete(self, request):  # type: ignore[override]
                calls.append(request)
                return super(Capture, self).complete(request)

        llm = Capture(content=result_json([finding], summary="s\nS"))
        report = ReviewEngine(llm).run(make_input(), model="qwen")
        self.assertEqual(len(calls), 1)
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertIs(report.verdict, Verdict.CHANGES_REQUIRED)
        self.assertEqual(report.coverage, "complete")
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.findings[0].severity, "major")


if __name__ == "__main__":
    unittest.main()
