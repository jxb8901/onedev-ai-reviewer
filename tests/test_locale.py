"""#36 review language selection and localized Markdown reports."""

from __future__ import print_function

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from oar.cli import main
from oar.config import ConfigError, parse_config
from oar.diagnostics import ExecutionStatus
from oar.locale import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    LanguageError,
    locale_instruction,
    markdown_catalog,
    normalize_language,
    resolve_language,
    severity_label,
    system_prompt_for,
    verdict_label,
)
from oar.llm import MockLLMClient, Usage
from oar.publisher import CommentPublisher, MockTransport, render_markdown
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
        "language": "en",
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
        "summary": "summary text",
        "findings": (
            Finding(
                severity="major",
                path="app.py",
                line=1,
                message="msg",
                evidence="ev",
            ),
        ),
        "coverage": "complete",
        "diff_evidence_source": "test",
        "language": "en",
    }
    base.update(overrides)
    return ReviewReport(**base)


class NormalizeLanguageTests(unittest.TestCase):
    def test_supported_exact_tags(self):
        for tag in SUPPORTED_LANGUAGES:
            self.assertEqual(normalize_language(tag), tag)

    def test_rejects_invalid(self):
        for bad in ("", " EN", "en-US", "zh_CN", "zh", "fr", "Zh-CN", None, 1):
            with self.assertRaises(LanguageError):
                normalize_language(bad)

    def test_resolve_precedence_cli_over_config(self):
        self.assertEqual(
            resolve_language("zh-CN", explicit="zh-TW"), "zh-TW"
        )
        self.assertEqual(resolve_language("zh-CN", explicit=None), "zh-CN")
        self.assertEqual(resolve_language(None, explicit=None), "en")
        self.assertEqual(resolve_language("", explicit=None), "en")


class ConfigLanguageTests(unittest.TestCase):
    def _raw(self, **review):
        raw = {
            "version": 1,
            "models": {"qwen": {"enabled": True}},
        }
        if review:
            raw["review"] = review
        return raw

    def test_default_language_when_review_omitted(self):
        cfg = parse_config(self._raw(), source="test")
        self.assertEqual(cfg.review.language, DEFAULT_LANGUAGE)

    def test_accepts_supported_languages(self):
        for tag in SUPPORTED_LANGUAGES:
            cfg = parse_config(self._raw(language=tag), source="test")
            self.assertEqual(cfg.review.language, tag)

    def test_rejects_invalid_language(self):
        with self.assertRaisesRegex(ConfigError, "review.language"):
            parse_config(self._raw(language="zh_CN"), source="test")

    def test_rejects_unknown_review_keys(self):
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            parse_config(self._raw(language="en", extra=1), source="test")


class PromptLocaleTests(unittest.TestCase):
    def test_english_system_prompt_byte_identical(self):
        self.assertEqual(system_prompt_for(_SYSTEM_PROMPT, "en"), _SYSTEM_PROMPT)
        self.assertEqual(locale_instruction("en"), "")

    def test_locale_instruction_measured_in_budget(self):
        en = measure_prompt_bytes(make_input(language="en"), ())
        zh = measure_prompt_bytes(make_input(language="zh-CN"), ())
        tw = measure_prompt_bytes(make_input(language="zh-TW"), ())
        extra_cn = len((" " + locale_instruction("zh-CN")).encode("utf-8"))
        extra_tw = len((" " + locale_instruction("zh-TW")).encode("utf-8"))
        self.assertEqual(zh, en + extra_cn)
        self.assertEqual(tw, en + extra_tw)
        self.assertGreater(zh, en)
        self.assertIn("zh-CN", locale_instruction("zh-CN"))
        self.assertIn("zh-TW", locale_instruction("zh-TW"))

    def test_engine_sends_locale_instruction_single_call(self):
        calls = []  # type: List[Any]

        class Capture(MockLLMClient):
            def complete(self, request):  # type: ignore[override]
                calls.append(request)
                return super(Capture, self).complete(request)

        llm = Capture(content=result_json(summary="摘要：无问题"))
        report = ReviewEngine(llm).run(
            make_input(language="zh-CN"), model="qwen"
        )
        self.assertEqual(len(calls), 1)
        system = calls[0].messages[0].content
        self.assertIn(locale_instruction("zh-CN"), system)
        self.assertTrue(system.startswith(_SYSTEM_PROMPT))
        self.assertEqual(report.language, "zh-CN")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertIs(report.verdict, Verdict.NO_FINDINGS)
        self.assertEqual(report.coverage, "complete")
        self.assertIn("摘要", report.summary)

    def test_english_engine_unchanged_prompt_and_call_count(self):
        calls = []  # type: List[Any]

        class Capture(MockLLMClient):
            def complete(self, request):  # type: ignore[override]
                calls.append(request)
                return super(Capture, self).complete(request)

        llm = Capture(content=result_json())
        report = ReviewEngine(llm).run(make_input(), model="qwen")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].messages[0].content, _SYSTEM_PROMPT)
        self.assertEqual(report.language, "en")
        self.assertIs(report.verdict, Verdict.NO_FINDINGS)


class MarkdownLocaleTests(unittest.TestCase):
    def test_english_compatibility(self):
        text = render_markdown(make_report())
        self.assertIn("## Advisory AI review", text)
        self.assertIn("Advisory only:", text)
        self.assertIn("**Advisory verdict:** Changes required", text)
        self.assertIn("### Summary", text)
        self.assertIn("### Findings (1)", text)
        self.assertIn("**warning**", text)  # canonical mapped severity
        self.assertIn("oar-review:v1", text)

    def test_all_locales_headings_verdict_severity(self):
        for lang in SUPPORTED_LANGUAGES:
            text = render_markdown(make_report(language=lang), language=lang)
            catalog = markdown_catalog(lang)
            self.assertIn(str(catalog["heading_current"]), text)
            self.assertIn(str(catalog["advisory_notice"]), text)
            self.assertIn(verdict_label(Verdict.CHANGES_REQUIRED, lang), text)
            self.assertIn(severity_label(Severity.WARNING.value, lang), text)
            self.assertIn(str(catalog["summary_heading"]), text)
            # Marker / SHAs / paths stay English/canonical (paths escaped).
            self.assertIn("oar-review:v1", text)
            self.assertIn(SOURCE, text)
            self.assertIn("app\\.py", text)

    def test_utf8_chinese_summary_and_escaping(self):
        report = make_report(
            language="zh-CN",
            summary="摘要：`code` 与 **bold** <script>",
            findings=(
                Finding(
                    severity="major",
                    path="app.py",
                    line=2,
                    message="发现：注入 #heading",
                    evidence="证据：@user",
                ),
            ),
        )
        text = render_markdown(report)
        self.assertIn("摘要", text)
        self.assertIn("\\`code\\`", text)
        self.assertIn("\\*\\*bold\\*\\*", text)
        self.assertIn("\\#heading", text)
        self.assertIn("\\@user", text)
        self.assertIn("**警告**", text)
        # Round-trip as UTF-8 Markdown bytes.
        encoded = text.encode("utf-8")
        self.assertEqual(encoded.decode("utf-8"), text)

    def test_zh_tw_catalog(self):
        text = render_markdown(make_report(language="zh-TW", findings=()))
        self.assertIn("## AI 諮詢評審", text)
        self.assertIn("僅供參考", text)
        self.assertIn("需要修改", text)
        self.assertIn("針對所審閱的差異未報告發現項。", text)

    def test_publisher_uses_report_language(self):
        transport = MockTransport(receipt_id="c1")
        publisher = CommentPublisher(transport, dry_run=False)
        receipt = publisher.publish(make_report(language="zh-CN"))
        self.assertTrue(receipt.published)
        body = transport.calls[0]["body"]
        self.assertIn("## AI 咨询评审", body)
        self.assertIn("仅供参考", body)


class CliLanguageTests(unittest.TestCase):
    def _write_diff(self, directory):
        # type: (str) -> str
        path = os.path.join(directory, "d.patch")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("diff --git a/app.py b/app.py\n+x\n")
        return path

    def _write_config(self, directory, language="zh-CN"):
        # type: (str, str) -> str
        path = os.path.join(directory, "cfg.json")
        raw = {
            "version": 1,
            "default_model": "qwen",
            "review": {"language": language},
            "models": {"qwen": {"enabled": True}},
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(raw, handle)
        return path

    def test_cli_override_and_invalid_before_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = self._write_diff(tmp)
            cfg = self._write_config(tmp, language="zh-CN")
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
                "--config",
                cfg,
                "--language",
                "zh-TW",
            ]
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
            self.assertEqual(code, 0)
            self.assertIn("status: COMPLETED", out.getvalue())
            self.assertIn("verdict: NO_FINDINGS", out.getvalue())

            bad = list(argv)
            # replace language value
            idx = bad.index("--language")
            bad[idx + 1] = "nope"
            out2 = io.StringIO()
            err2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                code2 = main(bad)
            self.assertEqual(code2, 2)
            self.assertRegex(err2.getvalue(), r"unsupported review language")

    def test_help_mentions_language(self):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                main(["review", "--help"])
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        self.assertIn("--language", out.getvalue())


class ZeroExtraCallAndCoverageTests(unittest.TestCase):
    def test_findings_verdict_coverage_unchanged_across_locales(self):
        finding = {
            "severity": "major",
            "path": "app.py",
            "line": 1,
            "message": "问题",
            "evidence": "证据",
        }
        for lang in SUPPORTED_LANGUAGES:
            llm = MockLLMClient(content=result_json([finding], summary="s"))
            report = ReviewEngine(llm).run(
                make_input(language=lang), model="qwen"
            )
            self.assertIs(report.status, ExecutionStatus.COMPLETED)
            self.assertIs(report.verdict, Verdict.CHANGES_REQUIRED)
            self.assertEqual(report.coverage, "complete")
            self.assertEqual(len(report.findings), 1)
            self.assertEqual(report.findings[0].severity, "major")
            self.assertEqual(report.language, lang)


if __name__ == "__main__":
    unittest.main()
